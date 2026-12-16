import type { Component } from 'vue'
import type { Column } from '../components/DataTable.vue'
import type { Field, FormSpec } from './forms'
import type { Row } from './api'
export type Action = {
  label: string; icon?: Component; danger?: boolean; confirm?: string
  show?: (row: Row, data: Row) => boolean
  form?: (row: Row, data: Row) => FormSpec | Promise<FormSpec>
  run?: (row: Row, data: Row) => Promise<any>
  detail?: 'order' | 'agent' | 'agent-order' | 'recharge' | 'audit' | 'downloads' | 'record' | 'code' | 'product' | 'application'
  detailId?: (row: Row) => number
  warranty?: boolean
}
export type Resource = {
  key: string; title: string; url: string; pageData?: boolean; serverPaging?: boolean; searchKey?: string | false
  searchPlaceholder?: string
  searchFields?: string[]
  query?: (values: Row) => Row
  rows?: (data: Row) => Row[]; columns: Column[]; filters?: Field[]
  actions?: Action[]; rowActions?: Action[]; batch?: Action[]
  actionPlacement?: 'summary'
  rowKey?: string; size?: number
  operationsWidth?: number
  sorts?: string[]
}
export const col = (key: string, label: string, type?: Column['type'], minWidth = 130): Column => ({ key, label, type, minWidth })
