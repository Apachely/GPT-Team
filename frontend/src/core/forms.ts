import type { Row } from './api'
export type Option = { label: string; value: string | number | boolean }
export type Field = {
  key: string; label: string; type?: 'text' | 'textarea' | 'password' | 'number' | 'select' | 'switch' | 'date' | 'datetime' | 'image'
  required?: boolean; default?: any; min?: number; max?: number; precision?: number; placeholder?: string
  options?: Option[]; multiple?: boolean; visible?: (values: Row) => boolean; disabled?: boolean; disabledWhen?: (values: Row) => boolean
  optionsFrom?: (data: Row) => Option[]
  onChange?: (value: any, values: Row) => void
  advanced?: boolean; wide?: boolean; section?: string; segmented?: boolean; rows?: number; help?: string
}
export type FormSpec = {
  title: string; fields: Field[]; values?: Row; submit: (values: Row) => Promise<any>
  submitLabel?: string
  summary?: (values: Row) => string
  fileImport?: { field: string; accept: string }
  includeHidden?: boolean
  columns?: 1 | 2
  transientFields?: string[]
  extraDirty?: () => boolean
  extraBusy?: () => boolean
  review?: { title: string; description?: string; rows: string[][]; label: string }
}
export const inSection = (section: string, fields: Field[]): Field[] => fields.map(field => ({ ...field, section }))
export const options = (values: Record<string, string>): Option[] => Object.entries(values).map(([value, label]) => ({ value, label }))
export const text = (key: string, label: string, required = false): Field => ({ key, label, required })
export const number = (key: string, label: string, value = 0, min = 0, max = 1000000): Field => ({ key, label, type: 'number', default: value, min, max, precision: 0 })
export const optionalNumber = (key: string, label: string, min = 1): Field => ({ key, label, type: 'number', min, max: 1000000, precision: 0 })
export const toggle = (key: string, label: string, value = false): Field => ({ key, label, type: 'switch', default: value })
export const select = (key: string, label: string, values: Record<string, string>, value?: string): Field => ({ key, label, type: 'select', options: options(values), default: value })
export const textarea = (key: string, label: string, required = false): Field => ({ key, label, type: 'textarea', required })
export const secret = (key: string, label: string, required = false): Field => ({ key, label, type: 'password', required, placeholder: required ? '' : '留空保持原值' })
