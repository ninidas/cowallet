const BASE = '/api'

function getToken() {
  return localStorage.getItem('token')
}

// Déconnexion : on oublie la session mais pas la langue choisie sur l'appareil
const KEEP_ON_LOGOUT = ['cowallet_lang']
export function clearSession() {
  Object.keys(localStorage).filter(k => !KEEP_ON_LOGOUT.includes(k)).forEach(k => localStorage.removeItem(k))
}

// Simple in-memory cache with TTL
const _cache = {}
const TTL = 45_000 // 45 seconds

function cached(key, fn) {
  const entry = _cache[key]
  if (entry && Date.now() < entry.expiresAt) return Promise.resolve(entry.data)
  return fn().then(data => {
    _cache[key] = { data, expiresAt: Date.now() + TTL }
    return data
  })
}

function invalidate(...keys) {
  keys.forEach(k => {
    if (k.endsWith('*')) {
      const prefix = k.slice(0, -1)
      Object.keys(_cache).filter(x => x.startsWith(prefix)).forEach(x => delete _cache[x])
    } else {
      delete _cache[k]
    }
  })
}

export function clearCache() {
  Object.keys(_cache).forEach(k => delete _cache[k])
}

async function request(path, options = {}) {
  const token = getToken()
  const res = await fetch(`${BASE}${path}`, {
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    ...options,
  })

  if (res.status === 401) {
    if (token) {
      clearSession()
      window.location.href = '/login'
      return
    }
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Invalid credentials')
  }

  if (res.status === 429) throw new Error('Too many attempts')

  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    // Saisie refusée par le serveur (422) : une liste d'erreurs, pas un texte
    if (Array.isArray(err.detail)) {
      throw new Error(err.detail.some(e => e.type === 'string_too_long') ? 'Text too long' : 'Invalid input')
    }
    throw new Error(err.detail || 'An error occurred')
  }

  if (res.status === 204) return null
  return res.json()
}

export const api = {
  getConfig:       ()           => request('/config'),
  setupStatus:          ()      => request('/setup/status'),
  registrationStatus:   ()      => request('/setup/registration-status'),
  setup:                (data)  => request('/setup', { method: 'POST', body: JSON.stringify(data) }),
  login:           (u, p)       => request('/auth/login', { method: 'POST', body: JSON.stringify({ username: u, password: p }) }),
  register:        (u, p)       => request('/users/register', { method: 'POST', body: JSON.stringify({ username: u, password: p }) }),
  deleteAccount:   (password)   => request('/users/me', { method: 'DELETE', body: JSON.stringify({ password }) }),

  getMyGroup:      ()           => request('/groups/me'),
  createGroup:     (data)       => request('/groups', { method: 'POST', body: JSON.stringify(data) }),
  joinGroup:       (code)       => request('/groups/join', { method: 'POST', body: JSON.stringify({ invite_code: code }) }),
  renameGroup:     (name)       => request('/groups/me/name',     { method: 'PATCH', body: JSON.stringify({ name }) }),
  updateCurrency:  (currency)   => request('/groups/me/currency', { method: 'PATCH', body: JSON.stringify({ currency }) }),

  getStats:        (year)       => cached(`stats:${year ?? 'all'}`, () => request(`/stats${year ? `?year=${year}` : ''}`)),
  updateSettings:  (data)       => request('/settings', { method: 'PATCH', body: JSON.stringify(data) }),
  getMonths:       ()           => cached('months', () => request('/months')),
  search:          (q)          => request(`/search?q=${encodeURIComponent(q)}`),
  createMonth:     (data)       => request('/months', { method: 'POST', body: JSON.stringify(data) })
                                     .then(r => { invalidate('months', 'stats') ; return r }),
  getMonth:        (id)         => cached(`month:${id}`, () => request(`/months/${id}`)),
  deleteMonth:     (id)         => request(`/months/${id}`, { method: 'DELETE' })
                                     .then(r => { invalidate('months', `month:${id}`, 'stats') ; return r }),
  deleteMonths:    (ids)        => request('/months/bulk', { method: 'DELETE', body: JSON.stringify({ ids }) })
                                     .then(r => { invalidate('months', 'stats') ; return r }),
  updateTransfer:  (id, data)   => request(`/months/${id}/transfer`, { method: 'PATCH', body: JSON.stringify(data) })
                                     .then(r => { invalidate('months', `month:${id}`) ; return r }),
  updateShare:     (id, data)   => request(`/months/${id}/share`, { method: 'PATCH', body: JSON.stringify(data) })
                                     .then(r => { invalidate('months', `month:${id}`, 'stats') ; return r }),

  exportCsv: async () => {
    const res = await fetch('/api/export/csv', {
      headers: { Authorization: `Bearer ${getToken()}` },
    })
    if (!res.ok) throw new Error('Export failed')
    const blob = await res.blob()
    const url  = URL.createObjectURL(blob)
    const a    = document.createElement('a')
    a.href     = url
    a.download = `cowallet-export-${new Date().toISOString().slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
  },

  getCategories:        ()           => cached('categories', () => request('/categories')),
  createCategory:       (data)       => request('/categories', { method: 'POST', body: JSON.stringify(data) })
                                          .then(r => { invalidate('categories') ; return r }),
  updateCategory:       (id, data)   => request(`/categories/${id}`, { method: 'PATCH', body: JSON.stringify(data) })
                                          .then(r => { invalidate('categories', 'months', 'month:*', 'stats') ; return r }),
  deleteCategory:       (id)         => request(`/categories/${id}`, { method: 'DELETE' })
                                          .then(r => { invalidate('categories') ; return r }),

  getPaymentMethods:    ()           => cached('payment_methods', () => request('/payment-methods')),
  createPaymentMethod:  (data)       => request('/payment-methods', { method: 'POST', body: JSON.stringify(data) })
                                          .then(r => { invalidate('payment_methods') ; return r }),
  updatePaymentMethod:  (id, data)   => request(`/payment-methods/${id}`, { method: 'PATCH', body: JSON.stringify(data) })
                                          .then(r => { invalidate('payment_methods') ; return r }),
  deletePaymentMethod:  (id)         => request(`/payment-methods/${id}`, { method: 'DELETE' })
                                          .then(r => { invalidate('payment_methods') ; return r }),

  getBudget:           ()           => cached('budget', () => request('/budget')),
  getBudgetSeeded:     ()           => request('/budget/seeded'),
  createBudgetEntry:   (data)       => request('/budget', { method: 'POST', body: JSON.stringify(data) })
                                         .then(r => { invalidate('budget') ; return r }),
  updateBudgetEntry:   (id, data)   => request(`/budget/${id}`, { method: 'PATCH', body: JSON.stringify(data) })
                                         .then(r => { invalidate('budget') ; return r }),
  deleteBudgetEntry:   (id)         => request(`/budget/${id}`, { method: 'DELETE' })
                                         .then(r => { invalidate('budget') ; return r }),

  // Bank sync
  getBankStatus:        (consent = true) => request(consent ? '/bank/status' : '/bank/status?consent=false'),
  getAspsps:            (country = 'FR') => request(`/bank/aspsps?country=${country}`),
  startBankConnect:     (return_to, aspsp_name, aspsp_country = 'FR') => request('/bank/connect', { method: 'POST', body: JSON.stringify({ return_to, aspsp_name, aspsp_country }) }),
  finishBankConnect:    (auth_code, state) => request('/bank/finish', { method: 'POST', body: JSON.stringify({ auth_code, state }) }),
  toggleBankAccount:    (id)          => request(`/bank/accounts/${id}`, { method: 'PATCH' }),
  deleteBankConnection: ()            => request('/bank/connection', { method: 'DELETE' }),
  getBankTransactions:  (from_date, to_date) => request(`/bank/transactions?${from_date ? `from_date=${from_date}` : ''}${to_date ? `&to_date=${to_date}` : ''}`),
  importTransactions:   (data)        => request('/bank/transactions/import', { method: 'POST', body: JSON.stringify(data) })
                                          .then(r => { invalidate('months', 'stats') ; return r }),
  getMonthTransactions: (mid)         => request(`/bank/months/${mid}/transactions`),
  categorizeTransaction:(id, cat)     => api.updateTransaction(id, { category: cat }),
  // Seuls les champs envoyés changent : { category }, { note } ou les deux
  updateTransaction:    (id, fields)  => request(`/bank/transactions/${id}`, { method: 'PATCH', body: JSON.stringify(fields) })
                                          .then(r => { invalidate('months', 'stats') ; return r }),
  deleteTransaction:    (id)          => request(`/bank/transactions/${id}`, { method: 'DELETE' })
                                          .then(r => { invalidate('months', 'stats') ; return r }),
  getBudgetVsActual:    (mid)         => request(`/bank/months/${mid}/budget-vs-actual?_=${Date.now()}`),
  getBudgetSuggestions: (mid)         => request(`/bank/months/${mid}/budget-suggestions?_=${Date.now()}`),

  getVapidPublicKey:   ()     => request('/push/vapid-public'),
  subscribePush:       (data) => request('/push/subscribe',   { method: 'POST',   body: JSON.stringify(data) }),
  unsubscribePush:     (data) => request('/push/subscribe',   { method: 'DELETE', body: JSON.stringify(data) }),

  getChargeSuggestions: () => cached('suggestions', () => request('/charges/suggestions')),
  addCharge:       (mid, data)  => request(`/months/${mid}/charges`, { method: 'POST', body: JSON.stringify(data) })
                                     .then(r => { invalidate('months', 'month:*', 'stats', 'suggestions') ; return r }),
  updateCharge:    (id, data)   => request(`/charges/${id}`, { method: 'PUT', body: JSON.stringify(data) })
                                     .then(r => { invalidate('months', 'month:*', 'stats') ; return r }),
  fixInstallments: (id, installments_left) => request(`/charges/${id}/fix-installments`, { method: 'POST', body: JSON.stringify({ installments_left }) })
                                     .then(r => { invalidate('months', 'month:*', 'stats') ; return r }),
  deleteCharge:    (id)         => request(`/charges/${id}`, { method: 'DELETE' })
                                     .then(r => { invalidate('months', 'month:*', 'stats') ; return r }),
}
