function fmtTime(ts) {
  if (!ts) return '-'
  try {
    return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false })
  } catch {
    return '-'
  }
}

async function refreshStatus() {
  const res = await chrome.runtime.sendMessage({ type: 'status' })
  if (!res) return

  const instanceBadge = document.getElementById('instanceBadge')
  const gwBadge = document.getElementById('gwBadge')
  const loginBadge = document.getElementById('loginBadge')
  const statusMsg = document.getElementById('statusMsg')
  const browserLabelInput = document.getElementById('browserLabelInput')
  const baseUrlInput = document.getElementById('baseUrlInput')
  const pwdInput = document.getElementById('pwdInput')
  const openPanelLink = document.getElementById('openPanelLink')

  if (instanceBadge && res.identity) {
    instanceBadge.textContent = `${res.identity.browserLabel} (${res.identity.instanceId.slice(-6)})`
    instanceBadge.className = 'badge ok'
  }

  if (res.gatewayReachable) {
    gwBadge.textContent = '已连接'
    gwBadge.className = 'badge ok'
  } else {
    gwBadge.textContent = '未连接'
    gwBadge.className = 'badge warn'
  }

  if (res.hasLogin) {
    loginBadge.textContent = `已登录 (${res.cookieCount} 项)`
    loginBadge.className = 'badge ok'
  } else {
    loginBadge.textContent = '未登录'
    loginBadge.className = 'badge warn'
  }

  const last = res.lastResult
  if (last && last.message) {
    statusMsg.textContent = `最近 (${fmtTime(last.at)})：${last.message}`
  } else {
    statusMsg.textContent = '等待首次同步...'
  }

  if (browserLabelInput && !browserLabelInput.dataset.dirty) {
    browserLabelInput.value = res.identity?.browserLabel || ''
  }
  if (baseUrlInput && !baseUrlInput.dataset.dirty) {
    baseUrlInput.value = res.settings?.baseUrl || 'http://127.0.0.1:8080'
  }
  if (pwdInput && !pwdInput.dataset.dirty) {
    pwdInput.value = res.settings?.webPassword || ''
  }
  if (openPanelLink) {
    openPanelLink.href = `${(res.settings?.baseUrl || 'http://127.0.0.1:8080').replace(/\/+$/, '')}/`
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const browserLabelInput = document.getElementById('browserLabelInput')
  const baseUrlInput = document.getElementById('baseUrlInput')
  const pwdInput = document.getElementById('pwdInput')
  const syncBtn = document.getElementById('syncBtn')
  const refreshBtn = document.getElementById('refreshBtn')
  const importAllBtn = document.getElementById('importAllBtn')
  const saveBtn = document.getElementById('saveBtn')
  const statusMsg = document.getElementById('statusMsg')

  browserLabelInput?.addEventListener('input', () => { browserLabelInput.dataset.dirty = '1' })
  baseUrlInput?.addEventListener('input', () => { baseUrlInput.dataset.dirty = '1' })
  pwdInput?.addEventListener('input', () => { pwdInput.dataset.dirty = '1' })

  syncBtn?.addEventListener('click', async () => {
    syncBtn.disabled = true
    syncBtn.textContent = '同步中...'
    try {
      await chrome.runtime.sendMessage({ type: 'push-now' })
      await refreshStatus()
    } finally {
      syncBtn.disabled = false
      syncBtn.textContent = '同步已有号池'
    }
  })

  importAllBtn?.addEventListener('click', async () => {
    importAllBtn.disabled = true
    importAllBtn.textContent = '正在探活并导入全部账号...'
    try {
      await chrome.runtime.sendMessage({ type: 'import-all' })
      await refreshStatus()
    } finally {
      importAllBtn.disabled = false
      importAllBtn.textContent = '一键导入当前浏览器全部 PG Cookie'
    }
  })

  refreshBtn?.addEventListener('click', async () => {
    refreshBtn.disabled = true
    refreshBtn.textContent = '刷新中...'
    try {
      await chrome.runtime.sendMessage({ type: 'refresh-now' })
      await refreshStatus()
    } finally {
      refreshBtn.disabled = false
      refreshBtn.textContent = '无感知刷新 PG'
    }
  })

  saveBtn?.addEventListener('click', async () => {
    saveBtn.disabled = true
    try {
      await chrome.runtime.sendMessage({
        type: 'save-settings',
        browserLabel: browserLabelInput?.value?.trim() || '',
        baseUrl: baseUrlInput?.value?.trim() || 'http://127.0.0.1:8080',
        webPassword: pwdInput?.value || '',
      })
      delete browserLabelInput.dataset.dirty
      delete baseUrlInput.dataset.dirty
      delete pwdInput.dataset.dirty
      statusMsg.textContent = '设置已保存并已尝试同步。'
      await refreshStatus()
    } finally {
      saveBtn.disabled = false
    }
  })

  refreshStatus()
})
