import type { ReactNode } from 'react'

export interface StatItem {
  label: string
  value: ReactNode
  detail?: string
}

export function StatStrip({ items, label }: { items: readonly StatItem[]; label: string }) {
  return <dl className="stat-strip" aria-label={label}>
    {items.map(item => <div key={item.label}>
      <dt>{item.label}</dt>
      <dd>{item.value}{item.detail && <span className="stat-detail">{item.detail}</span>}</dd>
    </div>)}
  </dl>
}
