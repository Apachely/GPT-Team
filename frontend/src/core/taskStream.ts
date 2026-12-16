// @ts-ignore Shared public/admin transport.
import { watchTaskStream } from '../../../app/static/js/task-stream.js'
import type { Row } from './api'
export function taskStream(url: string, options: { headers?: Record<string, string>; onSnapshot: (value: Row) => void; onDone?: () => void; onError?: (error: Error) => void; onConnection?: (state: string) => void }): () => void {
  return watchTaskStream(url, options)
}
