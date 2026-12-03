// Todas as chamadas ao back passam por /api: em produção o nginx repassa para o
// container "back"; no `npm run dev` quem repassa é o proxy do Vite.
const API_BASE = import.meta.env.VITE_API_BASE_URL ?? '/api'

async function request(path, options) {
  let response
  try {
    response = await fetch(`${API_BASE}${path}`, options)
  } catch {
    throw new Error('não foi possível conectar ao servidor')
  }
  const data = await response.json().catch(() => ({}))
  if (!response.ok || data.error) {
    throw new Error(data.error || `o servidor respondeu com erro ${response.status}`)
  }
  return data
}

function post(path, body) {
  return request(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

// Publicações do BibDigital: scraping no back, leva minutos na primeira vez

export async function fetchArticles() {
  const data = await post('/scrapping', {})
  return data.articles ?? []
}

// Documentos do acervo do programa, já resumidos e simplificados pelo pipeline do back
export async function fetchPublications() {
  const data = await request('/publicacoes')
  return data.articles ?? []
}

// Arquivo original de um documento do acervo, servido pelo back como download
export function publicationFileUrl(file) {
  return `${API_BASE}/publicacoes/arquivo/${encodeURIComponent(file)}`
}

export async function simplifyArticle(article) {
  const data = await post('/simplify', { title: article.title, text: article.abstract })
  return data.simplified
}
