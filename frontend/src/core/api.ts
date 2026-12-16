import { csrfCookie, errorText, isSessionExpired, publicErrorText, queryString } from './format.mjs'

export type Row = Record<string, any>
export class ApiError extends Error {
  constructor(message: string, public status = 0, public data?: any) { super(message) }
}
type Options = { method?: string; body?: any; page?: boolean; signal?: AbortSignal; headers?: Record<string, string>; anonymous?: boolean; timeout?: number }

async function transport<T>(url: string, options: Options, consume: (response: Response) => Promise<T>): Promise<T> {
  const method = options.method || 'GET'
  const controller = new AbortController()
  const abort = () => controller.abort()
  options.signal?.addEventListener('abort', abort, { once: true })
  if (options.signal?.aborted) controller.abort()
  const timer = setTimeout(abort, options.timeout ?? 30000)
  try {
    const response = await fetch(url, {
      method, credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      headers: {
        Accept: options.page ? 'text/html' : 'application/json',
        ...(options.page ? { 'X-Workspace-Data': '1' } : {}),
        ...(method !== 'GET' ? { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfCookie(document.cookie) } : {}),
        ...options.headers,
      },
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      if (isSessionExpired(response.status) && !options.anonymous) window.dispatchEvent(new Event('console:session-expired'))
      const fallback = ({ 400: '提交内容无效，请检查填写项。', 401: '登录状态已失效，请重新登录。', 403: '当前账号没有执行此操作的权限。', 404: '请求的内容不存在或已被移除。', 409: '操作发生冲突，请刷新页面后重试。', 422: '提交内容无效，请检查填写项。', 429: '操作过于频繁，请稍后再试。' } as Record<number, string>)[response.status] || (response.status >= 500 ? '服务暂时不可用，请稍后重试。' : '操作未完成，请稍后重试。')
      const message = publicErrorText(data.detail?.message || data.detail || data.error || data.message, fallback)
      throw new ApiError(message, response.status, data)
    }
    return await consume(response)
  } catch (error) {
    if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError')
    if (error instanceof ApiError) throw error
    throw new ApiError(controller.signal.aborted ? '请求超时，请检查操作结果后再试' : '网络连接失败，请稍后重试')
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
  }
}

export async function request(url: string, options: Options = {}): Promise<Row> {
  return transport(url, options, async response => {
    if (response.status === 204) return { success: true }
    if (!response.headers.get('content-type')?.includes('application/json')) throw new ApiError('接口未返回有效数据，请刷新后重试')
    const data = await response.json()
    if (data.success === false) throw new ApiError(publicErrorText(data.error || data.message), response.status, data)
    return data
  })
}
export function pageData(url: string, query: Row = {}, signal?: AbortSignal) {
  const qs = queryString(query)
  return request(`${url}${qs ? `${url.includes('?') ? '&' : '?'}${qs}` : ''}`, { page: true, signal })
}
export function post(url: string, body: any = {}, options: Options = {}) {
  return request(url, { ...options, method: options.method || 'POST', body })
}
export async function download(url: string, filename: string, body?: any) {
  const blob = await transport(url, { method: body === undefined ? 'GET' : 'POST', body, timeout: 120000 }, response => response.blob())
  const objectUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = filename
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
}
export async function streamCommand(url: string, body: any, onEvent: (data: Row) => void, signal?: AbortSignal) {
  return transport(url, { method: 'POST', body, signal, timeout: 120000 }, async response => {
  if (response.headers.get('content-type')?.includes('application/json')) {
    const value = await response.json()
    if (value.success === false) throw new ApiError(errorText(value.error || value.message))
    onEvent(value)
    return
  }
  const reader = response.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const consume = (line: string) => {
    const text = line.replace(/^data:\s*/, '').trim()
    if (!text || text.startsWith('event:') || text.startsWith(':')) return
    try { onEvent(JSON.parse(text)) } catch { /* SSE separators are not business events. */ }
  }
  const abort = () => { void reader.cancel() }
  signal?.addEventListener('abort', abort, { once: true })
  try {
    while (!signal?.aborted) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() || ''
      lines.forEach(consume)
    }
    consume(buffer + decoder.decode())
  } finally {
    signal?.removeEventListener('abort', abort)
    reader.releaseLock()
  }
  })
}
