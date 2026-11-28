type Camel<S extends string> = S extends `${infer First}-${infer Rest}` ? `${First}${Capitalize<Camel<Rest>>}` : S

/** 保留规范 DOM ID 的完整字面量，用其页面内路径推导公开的驼峰键。 */
export function fixedIds<const P extends string, const Id extends `${P}-${string}`>(prefix: P, ...ids: Id[]) {
  return Object.fromEntries(ids.map(id => {
    const key = id.slice(prefix.length + 1).replace(/-([a-z0-9])/g, (_, ch: string) => ch.toUpperCase())
    return [key, id]
  })) as { readonly [V in Id as V extends `${P}-${infer Name}` ? Camel<Name> : never]: V }
}
