import { request } from '../http'

/** 区分没有请求体与调用方显式传入请求体的两种请求。 */
export function post<T>(path: string, ...body: [] | [unknown]): Promise<T> {
  return request<T>(path, body.length ? { method: 'POST', body: body[0] } : { method: 'POST' })
}
