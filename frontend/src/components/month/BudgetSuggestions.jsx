import { useState, useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { api } from '../../api'
import { useFmt } from '../../hooks/useFmt'
import { cleanAmountInput, parseAmount } from '../../utils/amount'

const IGNORED_KEY = (monthId) => `cowallet_budget_sugg_ignored_${monthId}`

function readIgnored(monthId) {
  try { return JSON.parse(localStorage.getItem(IGNORED_KEY(monthId)) ?? '[]') } catch { return [] }
}

// Mois pas encore commencé : les catégories qui dépassent leur budget depuis plusieurs mois. La moyenne sert de repère,
// le nouveau budget est choisi par le couple (rien n'est proposé d'office)
export default function BudgetSuggestions({ month, onApplied }) {
  const { t, i18n } = useTranslation()
  const fmt0 = useFmt({ maximumFractionDigits: 0 })
  const [rows, setRows]       = useState([])
  const [ignored, setIgnored] = useState(() => readIgnored(month.id))
  const [busy, setBusy]       = useState(null)
  const [message, setMessage] = useState(null)
  const [editing, setEditing] = useState(null)   // { category, value }

  useEffect(() => {
    api.getBudgetSuggestions(month.id).then(r => setRows(r.rows ?? [])).catch(() => setRows([]))
  }, [month.id, month.total])

  const locale = (i18n.resolvedLanguage || 'fr').startsWith('en') ? 'en-GB' : 'fr-FR'
  const shortMonth = (m) => new Intl.DateTimeFormat(locale, { month: 'short' }).format(new Date(m.year, m.month - 1, 1))

  function ignore(cat) {
    const next = [...ignored, cat]
    setIgnored(next)
    try { localStorage.setItem(IGNORED_KEY(month.id), JSON.stringify(next)) } catch { /* navigation privée */ }
  }

  async function apply(row) {
    const target = parseAmount(editing.value)
    if (isNaN(target) || target < 0) return
    setBusy(row.category)
    setMessage(null)
    try {
      // L'écart va sur la plus grosse ligne de la catégorie (« Courses »), pour ce mois seulement
      await api.updateCharge(row.charge_id, { amount: Math.round((row.charge_amount + target - row.budget) * 100) / 100 })
      setMessage({ ok: true, text: t('month_detail.sugg_done', { category: row.category, amount: fmt0(target) }) })
      setEditing(null)
      await onApplied()
    } catch {
      setMessage({ ok: false, text: t('month_detail.sugg_error') })
    } finally {
      setBusy(null)
    }
  }

  const visible = rows.filter(r => r.charge_id && !ignored.includes(r.category))
  if (!visible.length && !message) return null

  return (
    <div className="mb-4">
      <p className="text-xs font-semibold text-slate-400 uppercase tracking-wider mb-2 px-1">{t('month_detail.sugg_title')}</p>
      {visible.length > 0 && (
        <div className="bg-white rounded-2xl border border-violet-200 overflow-hidden">
          <p className="px-4 pt-3 text-xs text-slate-500">{t('month_detail.sugg_hint')}</p>
          <div className="divide-y divide-slate-100">
            {visible.map(r => (
              <div key={r.category} className="px-4 py-3">
                <div className="flex items-center justify-between gap-3">
                  <h3 className="flex items-center gap-2.5 text-sm font-bold text-slate-800">
                    <span className="w-2.5 h-2.5 rounded-full" style={{ backgroundColor: r.color }} />
                    {r.category}
                  </h3>
                  <span className="text-xs tabular-nums text-slate-500 text-right">
                    {t('month_detail.sugg_planned')} <span className="font-semibold text-slate-700">{fmt0(r.budget)}</span>
                    {' · '}{t('month_detail.sugg_average')} <span className="font-semibold text-red-600">{fmt0(r.average)}</span>
                  </span>
                </div>
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {r.months.map(m => (
                    <span key={`${m.year}-${m.month}`}
                      className={`px-2 py-0.5 rounded-full text-xs tabular-nums ${m.actual > m.budget ? 'bg-red-50 text-red-600' : 'bg-slate-100 text-slate-500'}`}>
                      {shortMonth(m)} {fmt0(m.actual)}
                    </span>
                  ))}
                </div>
                {editing?.category === r.category ? (
                  <form className="mt-3 flex items-center gap-2" onSubmit={e => { e.preventDefault(); apply(r) }}>
                    <label htmlFor={`sugg-${r.category}`} className="sr-only">{t('month_detail.sugg_new_budget', { category: r.category })}</label>
                    <div className="relative">
                      <input id={`sugg-${r.category}`} type="text" inputMode="decimal" autoComplete="off" autoFocus
                        value={editing.value} onChange={e => setEditing({ ...editing, value: cleanAmountInput(e.target.value) })}
                        className="w-28 pl-3 pr-7 py-1.5 rounded-full border border-slate-300 text-base sm:text-sm tabular-nums focus:outline-none focus:ring-2 focus:ring-violet-400" />
                      <span className="absolute right-3 top-1/2 -translate-y-1/2 text-sm text-slate-400" aria-hidden="true">€</span>
                    </div>
                    <button type="submit" disabled={busy !== null || isNaN(parseAmount(editing.value))}
                      className="hit whitespace-nowrap px-3 py-1.5 rounded-full bg-violet-600 text-white text-xs font-semibold active:bg-violet-700 disabled:opacity-50 transition">
                      {t('month_detail.sugg_save')}
                    </button>
                    <button type="button" onClick={() => setEditing(null)} disabled={busy !== null}
                      className="hit px-3 py-1.5 rounded-full text-xs font-medium text-slate-500 hover:bg-slate-100 transition">
                      {t('month_detail.sugg_cancel')}
                    </button>
                  </form>
                ) : (
                  <div className="mt-3 flex items-center gap-2">
                    <button onClick={() => setEditing({ category: r.category, value: String(r.budget).replace('.', ',') })} disabled={busy !== null}
                      className="hit whitespace-nowrap px-3 py-1.5 rounded-full bg-violet-600 text-white text-xs font-semibold active:bg-violet-700 disabled:opacity-50 transition">
                      {t('month_detail.sugg_adjust')}
                    </button>
                    <button onClick={() => ignore(r.category)} disabled={busy !== null}
                      className="hit px-3 py-1.5 rounded-full text-xs font-medium text-slate-500 hover:bg-slate-100 transition">
                      {t('month_detail.sugg_ignore')}
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
      {message && (
        <p role="status" className={`mt-2 px-1 text-xs font-medium ${message.ok ? 'text-emerald-600' : 'text-red-600'}`}>{message.text}</p>
      )}
    </div>
  )
}
