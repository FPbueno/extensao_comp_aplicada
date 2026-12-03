import { useCallback, useEffect, useMemo, useState } from 'react'
import { fetchArticles, fetchPublications } from '../api'
import { mergeSources } from '../utils/articles'

// As publicações vêm de duas fontes, e cada uma aparece assim que chega: o
// acervo do programa já vem processado e carrega na hora; o BibDigital é
// raspado pelo back e leva minutos na primeira consulta.
const SOURCES = {
  publications: { label: 'acervo do Programa Queimadas', fetch: fetchPublications },
  bibdigital: { label: 'Biblioteca Digital do INPE (BibDigital)', fetch: fetchArticles },
}

// Requisição compartilhada entre montagens: o StrictMode monta os componentes
// duas vezes em desenvolvimento, e cada scraping no back leva minutos.
const requests = {}

function requestSource(name) {
  requests[name] ??= SOURCES[name].fetch().catch((error) => {
    requests[name] = null
    throw error
  })
  return requests[name]
}

const LOADING = { status: 'loading', articles: [], error: null }

export function useArticles() {
  const [sources, setSources] = useState({ publications: LOADING, bibdigital: LOADING })
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let active = true
    for (const name of Object.keys(SOURCES)) {
      const update = (state) => active && setSources((current) => ({ ...current, [name]: state }))
      requestSource(name).then(
        (articles) => update({ status: 'success', articles, error: null }),
        (error) => update({ status: 'error', articles: [], error }),
      )
    }
    return () => {
      active = false
    }
  }, [attempt])

  // tenta de novo só as fontes que falharam
  const reload = useCallback(() => {
    setSources((current) =>
      Object.fromEntries(
        Object.entries(current).map(([name, state]) => [name, state.status === 'error' ? LOADING : state]),
      ),
    )
    setAttempt((n) => n + 1)
  }, [])

  const articles = useMemo(
    () => mergeSources(sources.publications.articles, sources.bibdigital.articles),
    [sources],
  )

  const entries = Object.entries(sources)
  const pending = entries.filter(([, state]) => state.status === 'loading').map(([name]) => SOURCES[name].label)
  const failed = entries
    .filter(([, state]) => state.status === 'error')
    .map(([name, state]) => ({ label: SOURCES[name].label, error: state.error }))

  // com alguma publicação na mão o catálogo já aparece; as outras fontes
  // ficam avisadas num banner (carregando ou com erro)
  let status = 'success'
  if (articles.length === 0 && pending.length > 0) status = 'loading'
  else if (articles.length === 0 && failed.length > 0) status = 'error'

  return { status, articles, error: failed[0]?.error ?? null, pending, failed, reload }
}
