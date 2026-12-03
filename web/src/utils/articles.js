import {
  faBook,
  faBookOpen,
  faBullhorn,
  faChalkboardUser,
  faClipboardList,
  faFileCode,
  faFileLines,
  faFilePdf,
  faFileWord,
  faFilm,
  faGlobe,
  faGraduationCap,
  faMicrophoneLines,
  faNewspaper,
  faPeopleGroup,
} from '@fortawesome/free-solid-svg-icons'

// Tipos de referência do BibDigital (e os três últimos, usados só no acervo
// do programa) -> rótulo em português e ícone
const REFERENCE_TYPES = {
  'Journal Article': { label: 'Artigo em periódico', icon: faNewspaper },
  'Conference Paper': { label: 'Trabalho em evento', icon: faPeopleGroup },
  'Conference Abstract': { label: 'Resumo em evento', icon: faMicrophoneLines },
  Thesis: { label: 'Tese ou dissertação', icon: faGraduationCap },
  Book: { label: 'Livro', icon: faBook },
  'Book or Monograph': { label: 'Livro ou monografia', icon: faBook },
  'Book Section': { label: 'Capítulo de livro', icon: faBookOpen },
  Report: { label: 'Relatório', icon: faClipboardList },
  'Audiovisual Material': { label: 'Material audiovisual', icon: faFilm },
  'Electronic Source': { label: 'Fonte eletrônica', icon: faGlobe },
  Document: { label: 'Documento técnico', icon: faFileLines },
  Presentation: { label: 'Palestra ou curso', icon: faChalkboardUser },
  News: { label: 'Divulgação e prêmios', icon: faBullhorn },
}

// O acervo do programa (data/catalogo_publicacoes.json no back) marca os documentos assim
export function isFromCollection(article) {
  return article.source === 'acervo_queimadas'
}

// Fontes das publicações, para o filtro do catálogo
export const SOURCES = {
  bibdigital: 'Biblioteca Digital do INPE',
  acervo: 'Acervo de documentos do programa',
}

export function sourceKey(article) {
  return isFromCollection(article) ? 'acervo' : 'bibdigital'
}

// Formato do arquivo de onde o texto de um documento do acervo foi transcrito
const FILE_FORMATS = {
  pdf: { label: 'PDF', name: 'PDF', icon: faFilePdf },
  doc: { label: 'DOC', name: 'Word', icon: faFileWord },
  docx: { label: 'DOCX', name: 'Word', icon: faFileWord },
  htm: { label: 'HTML', name: 'página HTML', icon: faFileCode },
  html: { label: 'HTML', name: 'página HTML', icon: faFileCode },
  mht: { label: 'MHT', name: 'página da web arquivada', icon: faFileCode },
}

export function fileFormatInfo(article) {
  const format = (article.format ?? '').toLowerCase()
  return FILE_FORMATS[format] ?? { label: format.toUpperCase() || 'ARQUIVO', name: 'arquivo', icon: faFileLines }
}

// 1288490 -> "1,2 MB"
export function formatFileSize(bytes) {
  if (!bytes) return null
  const units = ['B', 'KB', 'MB', 'GB']
  const exponent = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  const value = bytes / 1024 ** exponent
  const digits = exponent === 0 || value >= 100 ? 0 : 1
  return `${value.toLocaleString('pt-BR', { maximumFractionDigits: digits })} ${units[exponent]}`
}

// O BibDigital marca publicações fechadas no próprio tipo: "Journal Article restricted access"
const RESTRICTED_SUFFIX = /\s*restricted access$/i

export function baseReferenceType(type) {
  return (type ?? '').replace(RESTRICTED_SUFFIX, '')
}

export function isRestricted(article) {
  return RESTRICTED_SUFFIX.test(article.reference_type ?? '')
}

export function referenceTypeInfo(type) {
  const baseType = baseReferenceType(type)
  return REFERENCE_TYPES[baseType] ?? { label: baseType || 'Publicação', icon: faFileLines }
}

export function articleKey(article) {
  return article.identifier || article.citation_key || article.file || article.doi || article.title
}

// O mesmo trabalho pode estar nas duas fontes (mesmo DOI ou mesmo título). Fica
// a versão do acervo, que já traz a explicação pronta; se o acervo não
// conseguiu ler o documento, fica a do BibDigital, que tem o resumo cadastrado.
export function mergeSources(collection, bibdigital) {
  const merged = [...collection]
  const indexByKey = new Map()
  merged.forEach((article, index) => duplicateKeys(article).forEach((key) => indexByKey.set(key, index)))

  for (const article of bibdigital) {
    const index = duplicateKeys(article).map((key) => indexByKey.get(key)).find((i) => i !== undefined)
    if (index === undefined) {
      merged.push(article)
      continue
    }
    const twin = merged[index]
    const matched_authors = [...new Set([...(twin.matched_authors ?? []), ...(article.matched_authors ?? [])])]
    merged[index] = twin.simplified || !article.abstract ? { ...twin, matched_authors } : { ...article, matched_authors }
  }
  return merged
}

function duplicateKeys(article) {
  const title = normalize(article.title).replace(/[^a-z0-9]/g, '')
  return [article.doi && `doi:${article.doi.toLowerCase()}`, title.length >= 20 && `titulo:${title}`].filter(Boolean)
}

// Remove acentos e caixa para buscas e comparações ("Caíque" == "caique")
export function normalize(text) {
  return (text ?? '')
    .normalize('NFD')
    .replace(/\p{Diacritic}/gu, '')
    .toLowerCase()
}

// "Morelli, Fabiano; Setzer, Alberto W." -> ["Morelli, Fabiano", "Setzer, Alberto W."]
export function splitAuthors(authors) {
  return (authors ?? '')
    .split(';')
    .map((author) => author.trim())
    .filter(Boolean)
}

// "Morelli, Fabiano" -> "Fabiano Morelli"
export function displayName(author) {
  const [surname, given] = author.split(',').map((part) => part.trim())
  return given ? `${given} ${surname}` : surname
}

// Mesmo critério do back (_author_matches): sobrenome + inicial do primeiro nome
export function isProgramResearcher(author, matchedAuthors = []) {
  const [surname = '', given = ''] = author.split(',').map((part) => normalize(part.trim()))
  const lastSurname = surname.split(/\s+/).at(-1)
  return matchedAuthors.some((name) => {
    const tokens = normalize(name).split(/\s+/)
    return tokens.at(-1) === lastSurname && tokens[0][0] === given[0]
  })
}

export function searchableText(article) {
  return normalize(
    [
      article.title,
      article.authors,
      article.abstract,
      article.summary,
      article.year,
      referenceTypeInfo(article.reference_type).label,
      ...(article.matched_authors ?? []),
    ].join(' '),
  )
}

export const SORT_OPTIONS = {
  recent: { label: 'Mais recentes', compare: (a, b) => (b.year ?? '').localeCompare(a.year ?? '') },
  oldest: { label: 'Mais antigas', compare: (a, b) => (a.year ?? '9999').localeCompare(b.year ?? '9999') },
  title: { label: 'Título (A–Z)', compare: (a, b) => a.title.localeCompare(b.title, 'pt-BR') },
}
