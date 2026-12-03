import re

import requests


class LLMService:
    """
    Cliente do serviço de LLM (container "llm" do docker-compose: llama.cpp
    server, com API compatível com a da OpenAI). O serviço só faz a
    inferência - prompts e regras de simplificação ficam aqui no back, então
    trocar de servidor (Ollama, vLLM, API externa) é só mudar a URL.
    """

    # o modelo às vezes abre a resposta com um título ("**Resumo:**") mesmo
    # quando o prompt pede para não usar
    LEADING_HEADING = re.compile(r"^\s*(?:\*\*|#+\s*)?(?:resumo|summary|título|title)[^:\n]{0,30}:\s*(?:\*\*)?\s*", re.IGNORECASE)

    def __init__(self, base_url, system_prompt, timeout=180, summary_prompt=None, combine_prompt=None, title_prompt=None):
        self.base_url = base_url.rstrip("/")
        self.chat_url = f"{self.base_url}/v1/chat/completions"
        self.system_prompt = system_prompt
        self.summary_prompt = summary_prompt
        self.combine_prompt = combine_prompt
        self.title_prompt = title_prompt
        self.timeout = timeout
        self.session = requests.Session()

    def simplify(self, text, title=None):
        """
        Reescreve um texto técnico-científico (ex: resumo de um artigo) em
        linguagem acessível ao público leigo, seguindo o system_prompt do
        config.yaml. O título, quando existe, dá contexto ao modelo.
        """
        content = f"Título: {title}\n\nResumo:\n{text}" if title else text
        return self._chat(self.system_prompt, content, max_tokens=700)

    def summarize(self, chunks, title=None):
        """
        Resumo técnico de um documento longo demais para o contexto do modelo
        (4096 tokens no compose), em duas etapas: cada trecho é resumido
        separadamente com o summary_prompt e, se houver mais de um, os resumos
        parciais são juntados num só com o combine_prompt.
        """
        header = f"Título do documento: {title}\n\n" if title else ""
        partials = [
            self._chat(self.summary_prompt, f"{header}Trecho {i} de {len(chunks)}:\n{chunk}", max_tokens=350)
            for i, chunk in enumerate(chunks, start=1)
        ]
        if len(partials) == 1:
            return partials[0]
        joined = "\n\n".join(f"Resumo do trecho {i}:\n{partial}" for i, partial in enumerate(partials, start=1))
        return self._chat(self.combine_prompt, f"{header}{joined}", max_tokens=450)

    def extract_title(self, text):
        """Título do documento, a partir do começo do texto (quem confere se ele existe mesmo é quem chama)."""
        title = self._chat(self.title_prompt, text, max_tokens=80)
        return title.splitlines()[0].strip(" \"'“”*#.") if title else ""

    def model_name(self):
        """Nome do modelo carregado no servidor, para registrar a origem dos textos gerados."""
        response = self.session.get(f"{self.base_url}/v1/models", timeout=10)
        response.raise_for_status()
        return response.json()["data"][0]["id"]

    def _chat(self, system_prompt, content, max_tokens):
        response = self.session.post(
            self.chat_url,
            json={
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                # temperatura baixa: queremos fidelidade ao texto original, não criatividade
                "temperature": 0.3,
                "max_tokens": max_tokens,
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        text = response.json()["choices"][0]["message"]["content"].strip()
        return self.LEADING_HEADING.sub("", text, count=1).strip()
