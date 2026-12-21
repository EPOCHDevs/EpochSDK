import type { CreateForwardSession, ForwardApproval, ForwardSession } from './forward-wire.js'
export type { CreateForwardSession, ForwardApproval, ForwardSession } from './forward-wire.js'
export class ForwardSessionHTTPError extends Error { readonly status: number }
export interface ForwardSessionClientOptions {
  baseUrl: string
  token: string | (() => string | Promise<string>)
  fetch?: typeof fetch
}
interface RequestOptions { signal?: AbortSignal }
export class ForwardSessionClient {
  constructor(options: ForwardSessionClientOptions)
  create(monitor: string, request: CreateForwardSession, options?: RequestOptions): Promise<ForwardSession>
  read(monitor: string, options?: RequestOptions): Promise<ForwardSession>
  changeApproval(monitor: string, approval: ForwardApproval, options?: RequestOptions): Promise<ForwardSession>
  pause(monitor: string, options?: RequestOptions): Promise<ForwardSession>
  resume(monitor: string, options?: RequestOptions): Promise<ForwardSession>
  stop(monitor: string, options?: RequestOptions): Promise<ForwardSession>
}
