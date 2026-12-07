type SearchSource = { title: string; url: string }

const marker = '\n\n[NORN_SEARCH_SOURCES]\n'

export function splitSearchSources(content: string): { text: string; sources: SearchSource[] } {
  const index = content.lastIndexOf(marker)
  if (index < 0) return { text: content, sources: [] }

  let value: unknown
  try {
    value = JSON.parse(content.slice(index + marker.length))
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error
    return { text: content, sources: [] }
  }
  if (!Array.isArray(value)) return { text: content, sources: [] }

  const sources: SearchSource[] = []
  for (const item of value) {
    if (!item || typeof item !== 'object' || typeof item.title !== 'string' || typeof item.url !== 'string') continue
    try {
      const url = new URL(item.url)
      if (url.protocol === 'https:' || url.protocol === 'http:') {
        sources.push({ title: item.title, url: item.url })
      }
    } catch (error) {
      if (!(error instanceof TypeError)) throw error
    }
  }
  return { text: content.slice(0, index), sources }
}
