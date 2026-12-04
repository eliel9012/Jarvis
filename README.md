# JARVIS

[🇺🇸 English](README.en.md) · [🇧🇷 Português](README.md)

Assistente pessoal nativo macOS — **100% local**. Ouve, transcreve, responde e fala, tudo neste Mac, sem nenhuma API externa.

```
MICROFONE → VAD (app) → Whisper STT ─┐
                     texto digitado ─┤
                                     ▼
           RAG: Knowledge/ (BM25) ─→ Qwen 3.5 9B ⇄ ferramentas MCP (stdio)
                                     │
                                     ▼
                                 Kokoro Alex pt-BR (PCM em streaming) → alto-falantes
```

Whisper, Qwen e Kokoro rodam por MLX no backend local; o VAD roda no app.

## Arquitetura

```
~/Developer/Jarvis/
├── JarvisApp/            App SwiftUI nativo (XcodeGen → .xcodeproj)
│   ├── JarvisApp/        Fontes Swift (MVVM)
│   │   ├── Views/        Orb animado, conversa, waveform, settings
│   │   ├── ViewModels/   JarvisViewModel (máquina de estados)
│   │   ├── Managers/     Microfone, áudio, backend, histórico, login
│   │   └── Services/     BackendClient (HTTP :8765), BackendManager
│   └── JarvisAppTests/   Testes unitários
├── Backend/              Pipeline de ML em Python
│   ├── llm/              test_llm.py (benchmark MLX direto)
│   ├── stt/              transcribe.py, benchmark.py
│   ├── tts/              synthesize.py (CLI legada Qwen3-TTS, com voice cloning)
│   ├── api/              server.py (FastAPI em 127.0.0.1:8765), rag.py, mcp_client.py
│   └── scripts/          end_to_end.py (latência T0–T5)
├── Models/               Pesos locais do Qwen MLX (ignorados pelo Git)
├── Audio/{input,output,references}/
├── Logs/
├── Config/config.json    Modelos, portas, thresholds, RAG, MCP
├── Config/system_prompt.txt
├── Config/mcp.json       Servidores MCP locais (ignorado pelo Git)
├── Knowledge/            Notas .md/.txt para o RAG (ignorado pelo Git)
└── Benchmarks/           llm.json, stt.json, tts.json, end_to_end.json
```

Fluxo: o app captura áudio (AVFoundation, 16 kHz mono) e chama os serviços locais
`POST /stt` → `POST /chat` → `POST /tts/stream`. O backend usa Whisper MLX, o
Qwen 3.5 9B no próprio processo por MLX-LM e Kokoro MLX. O PCM é reproduzido diretamente
enquanto chega, sem criar um arquivo TTS no fluxo normal. Dentro do `/chat`, o
backend anexa trechos relevantes de `Knowledge/` (RAG) e deixa o Qwen chamar
ferramentas MCP antes de responder. Conversas digitadas,
transcrições STT e respostas do assistente ficam salvas localmente como texto
pelo SwiftData.

## Dependências

| Camada | Tecnologia | Repositório |
|---|---|---|
| Framework ML | MLX / MLX-LM / MLX-Audio | https://github.com/ml-explore/mlx · mlx-lm · https://github.com/Blaizzy/mlx-audio |
| STT | Whisper Large v3 Turbo (MLX) | https://github.com/Blaizzy/mlx-audio |
| LLM | Qwen 3.5 9B MLX 4-bit (carregado no backend) | https://huggingface.co/lmstudio-community/Qwen3.5-9B-MLX-4bit |
| TTS | Kokoro 82M, voz masculina Alex pt-BR (MLX) | https://github.com/gabrimatic/kokoro-mlx · https://huggingface.co/mlx-community/Kokoro-82M-bf16 |
| Runtime LLM | MLX-LM dentro do backend Jarvis | https://github.com/ml-explore/mlx-lm |
| Backend | FastAPI + uvicorn | https://fastapi.tiangolo.com |

> O Kokoro usa a implementação MLX nativa para Apple Silicon e a voz brasileira
> masculina `pm_alex`. O backend aquece o modelo ao iniciar para evitar latência
> na primeira resposta.

## Modelos Hugging Face

| Função | Modelo | Tamanho |
|---|---|---|
| LLM | `Models/Qwen3.5-9B-MLX-4bit` | 9B, MLX 4-bit; ~5,6 GB |
| STT | `mlx-community/whisper-large-v3-turbo-asr-fp16` | ~1.6 GB |
| TTS | `mlx-community/Kokoro-82M-bf16` | 82M; ~372 MB no cache local medido |

Os modelos TTS/STT ficam em `~/.cache/huggingface/hub/` (cache padrão).
O backend carrega os pesos diretamente por `mlx_lm.load`; não depende de LM
Studio, llama.cpp, Ollama nem de uma API LLM. Em uma instalação nova, baixe os
pesos uma vez para o diretório local do projeto:

```bash
cd ~/Developer/Jarvis
Backend/.venv/bin/hf download lmstudio-community/Qwen3.5-9B-MLX-4bit \
  --local-dir Models/Qwen3.5-9B-MLX-4bit
```

O template do Qwen usa `enable_thinking: false`: para um assistente de voz, isso
evita raciocínio interno antes da resposta.
O `Config/system_prompt.txt` é sempre inserido pelo backend antes do histórico.
Por padrão, o Jarvis responde em uma ou duas frases, com até cerca de 35 palavras,
sem Markdown; respostas longas continuam disponíveis quando forem solicitadas.

## Instalação

Pré-requisitos: Mac com Apple Silicon (MLX), macOS 14+ (o visual Liquid Glass
aparece no macOS 26+), Xcode 26+, [uv](https://docs.astral.sh/uv/) e XcodeGen
(`brew install xcodegen`).

```bash
# 1) Backend Python
cd ~/Developer/Jarvis/Backend
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -r requirements.txt

# 2) Qwen local — só é necessário na primeira instalação
cd ~/Developer/Jarvis
Backend/.venv/bin/hf download lmstudio-community/Qwen3.5-9B-MLX-4bit \
  --local-dir Models/Qwen3.5-9B-MLX-4bit

# 3) Backend JARVIS — carrega Qwen, Whisper e Kokoro por MLX
cd ~/Developer/Jarvis/Backend/api
python server.py          # 127.0.0.1:8765

# 4) App (gera o .xcodeproj e builda)
cd ~/Developer/Jarvis/JarvisApp
xcodegen generate
DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
  xcodebuild -project JarvisApp.xcodeproj -scheme JarvisApp -configuration Debug build
```

O app também inicia o backend sozinho (BackendManager) se a porta 8765 estiver
ociosa — não é obrigatório abrir o Terminal.

## Uso

- **Microfone**: fale normalmente; depois de detectar voz, o VAD local encerra após ~800 ms de silêncio. O botão Parar continua disponível.
- **Push to Talk**: ligue em Ajustes → Geral; depois segure `⌥ Space` para ouvir
  e solte para processar. Funciona com o Jarvis em foco ou em segundo plano (neste
  caso precisa de permissão de Acessibilidade; veja Troubleshooting).
- **Texto**: digite em "Pergunte ao Jarvis..." e pressione Enter.
- **LLM**: Qwen 3.5 9B local, com raciocínio desativado para reduzir a latência.
- **Voz**: Kokoro 82M, voz masculina Alex (`pm_alex`) em português brasileiro.
- **Histórico**: mensagens digitadas, transcrições STT e respostas são persistidas localmente com sua origem.
- **Orbe flutuante**: clique no ícone de sobreposição no canto superior direito para ocultar a janela e manter apenas o Jarvis sempre acima dos outros apps. O botão pequeno reabre a janela completa.
- **Áudio temporário**: capturas do microfone são apagadas após a transcrição,
  a menos que **Manter gravações de áudio** (Ajustes → Privacidade) esteja ligado;
  aí elas vão para `~/Library/Application Support/Jarvis/Recordings`. A fala em streaming não cria WAV; o endpoint legado apaga seus órfãos automaticamente.

### Movimento e feedback visual

- A abertura usa uma sequência nativa SwiftUI de anéis, orbe e letras escalonadas.
- O orbe diferencia visualmente `Ouvindo`, `Transcrevendo`, `Pensando`,
  `Gerando voz` e `Falando`, acompanhando as etapas reais do pipeline.
- A janela principal segue a interface escura de referência: status local e
  modelos no cabeçalho, waveform ampla, conversa compacta e composer único.
- As curvas, timelines e entradas em stagger foram adaptadas das técnicas do
  [GSAP](https://gsap.com/), sem incorporar JavaScript ou dependências web.
- A preferência **Reduzir Movimento** do macOS simplifica a abertura e pausa
  animações contínuas não essenciais.

## Build & execução

Ver acima. O produto final fica em
`~/Library/Developer/Xcode/DerivedData/JarvisApp-*/Build/Products/Debug/Jarvis.app`
(arm64).

## Ajustes

- **Geral**: Iniciar no login, Falar respostas, atalho push-to-talk.
- **LLM**: modelo, temperatura e máximo de tokens.
- **Voz**: Kokoro Alex pt-BR (padrão), outras vozes Kokoro ou VibeVoice experimental, e velocidade de fala.
- **Transcrição**: Whisper Turbo e idioma, sem usar a permissão de Reconhecimento de Fala da Apple.
- **Privacidade**: processamento local LIGADO, requisições de rede DESLIGADO,
  manter gravações de áudio (desligado por padrão).
- **Avançado**: status do backend, logs, modelos.

## RAG (notas locais)

Coloque arquivos `.md`, `.markdown` ou `.txt` em `Knowledge/` (subpastas valem).
A cada pergunta, o backend busca os trechos mais relevantes por BM25 em Python
puro — sem modelo de embeddings, sem rede — e anexa ao system prompt. O índice é
refeito sozinho quando algum arquivo muda.

- `GET /rag/search?q=...` mostra o que seria recuperado.
- `POST /rag/reindex` força reindexação.
- `/chat` devolve `sources` com os arquivos usados.
- Ajustes em `config.json` → `rag` (`enabled`, `dir`, `top_k`, `min_score`).

## MCP (ferramentas)

O backend é cliente MCP via stdio (JSON-RPC na mão, sem SDK). Copie
`Config/mcp.example.json` para `Config/mcp.json` e ajuste; o formato é o mesmo
do Claude Desktop (`mcpServers` → `command`, `args`, `env`, `cwd`, `disabled`,
`timeout`). As tools aparecem para o Qwen como `servidor__tool` pelo template
nativo de function calling; o backend executa a chamada, devolve o resultado e o
Qwen responde em voz. Máximo de `mcp.max_tool_steps` rodadas por pergunta.

- `GET /mcp` lista servidores e tools; `POST /mcp/reload` relê `mcp.json`.
- `/chat` devolve `tool_calls` com nome, argumentos e resultado.
- Só servidores stdio locais. Atenção: um servidor MCP roda com as permissões do
  seu usuário e pode acessar a rede — habilite só o que você confia.

## Privacidade

- Todo processamento acontece neste Mac.
- O app só fala com o próprio backend em `127.0.0.1:8765`.
- Qwen, Whisper e Kokoro são carregados diretamente dos arquivos locais por MLX.
- Únicas chamadas externas são **downloads iniciais de modelos** durante a
  instalação, a partir de:
  - `huggingface.co`, `cdn-lfs.huggingface.co` (modelos)
  - `github.com`, `pypi.org`, `files.pythonhosted.org` (código/pacotes)
- Nenhum áudio sai do dispositivo.
- O RAG lê só arquivos locais. Servidores MCP vêm todos desligados; os que você
  ligar em `Config/mcp.json` rodam com suas permissões e podem usar a rede.
- O histórico persistente contém somente texto e metadados; arquivos de áudio
  temporários não são mantidos depois de usados.

## Troubleshooting

- **Backend offline**: `curl http://127.0.0.1:8765/health`. Se o venv não
  existir, rode a etapa 1 da instalação. Veja `~/Developer/Jarvis/Logs/backend.out.log`.
- **LLM lento / sem resposta**: confirme que `Models/Qwen3.5-9B-MLX-4bit`
  existe. A primeira inicialização carrega ~5,6 GB e compila kernels Metal; as
  próximas respostas usam o modelo aquecido. Reduza `max_tokens` se necessário.
- **Microfone**: dê permissão em System Settings → Privacy & Security →
  Microphone (o app usa o bundle `com.local.jarvis`). O macOS exige essa
  confirmação na primeira utilização. O Jarvis não solicita mais a permissão
  separada de Reconhecimento de Fala da Apple.
- **Permissão reaparece após recompilar**: builds locais usam assinatura ad-hoc,
  e o macOS pode considerar cada novo binário outro app. Use sempre a mesma cópia
  Release instalada ou configure uma identidade Apple Development no Xcode para
  que a autorização sobreviva entre builds.
- **`⌥ Space` não responde**: confira se o atalho está ligado em Ajustes → Geral.
  Para usar com outro app em foco, autorize o Jarvis em System Settings →
  Privacy & Security → Accessibility e reabra o app.
- **Comando mal transcrito**: o Whisper turbo é preciso; se a cena for ruidosa,
  aproxime-se do microfone e reduza ruído ambiente; o VAD só encerra depois de detectar fala.

## Limpar modelos

```bash
rm -rf ~/.cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo-asr-fp16
rm -rf ~/.cache/huggingface/hub/models--mlx-community--Kokoro-82M-bf16
```

## Trocar LLM

Edite `Config/config.json` → `llm.model_path` e reinicie o backend. O caminho
pode ser absoluto ou relativo à raiz do projeto e deve apontar para um modelo
compatível com MLX-LM.

## Trocar TTS

Edite `Config/config.json` → `tts.model`, `tts.voice` e `tts.language`. As vozes
brasileiras incluídas são `pm_santa`, `pm_alex` e `pf_dora`; a lista que aparece
nos Ajustes vem de `tts.voices`.

### VibeVoice (opcional, experimental)

Em **Ajustes → Voz** dá para trocar o Kokoro por duas vozes experimentais em
português do Microsoft VibeVoice-Realtime 0.5B (feminina `pt-Spk0_woman` e
masculina `pt-Spk1_man`). O Kokoro continua sendo o padrão. As vozes só ficam
selecionáveis se o modelo e o tokenizer estiverem no cache local:

```bash
cd Backend && .venv/bin/hf download mlx-community/VibeVoice-Realtime-0.5B-fp16
.venv/bin/hf download Qwen/Qwen2.5-0.5B --include "tokenizer*" "vocab.json" "merges.txt" "config.json"
```

O VibeVoice carrega sob demanda (~2 s na primeira fala), sem descarregar o Kokoro,
e gera frase por frase. Medido no M3 Max: primeiro áudio em ~0,9 s com o modelo
quente e RTF ~0,47, contra 0,14 s e RTF 0,03 do Kokoro. A velocidade de fala não
se aplica, e nomes próprios às vezes saem errados na voz masculina. Configuração
em `tts.vibevoice`; `GET /tts/voices` lista as vozes e `POST /tts/stream` aceita
`voice` (por exemplo `vibevoice:pt-Spk0_woman`).

## Benchmark

Os números abaixo foram **medidos** nesta máquina (M3 Max, 64 GB), com os modelos
locais já aquecidos. Veja `Benchmarks/*.json`.

| Etapa | Medição |
|---|---|
| STT Whisper (5 s) | RTF 0.13 |
| STT Whisper (10 s) | RTF 0.06 |
| STT Whisper (30 s) | RTF 0.02 |
| LLM Qwen 3.5 9B (warm, Qwen + Kokoro residentes) | 18,7 tok/s; 38 tokens em 3,685 s |
| TTS Kokoro Alex pt-BR (warm) | 5.58 s de áudio em 0.151 s; RTF 0.027; 36.9× tempo real |
| End-to-end | rode novamente após a troca da LLM |

O número do Kokoro veio do caminho em streaming (`/tts/stream`). O
`end_to_end.py` mede o endpoint `/conversation` (WAV), não o streaming do app.

Para re-medir (com o backend rodando para o end-to-end; cada script grava em
`Benchmarks/` relativo à própria pasta):

```bash
cd ~/Developer/Jarvis/Backend
source .venv/bin/activate
python llm/test_llm.py
(cd stt && python benchmark.py)
(cd scripts && python end_to_end.py)
```

`tts/synthesize.py` é a CLI legada do Qwen3-TTS (mlx-audio): ela sobrescreve
`Benchmarks/tts.json` em outro formato e não mede o Kokoro em streaming.

## Atualizar

```bash
cd ~/Developer/Jarvis && git pull
cd Backend && source .venv/bin/activate && uv pip install -r requirements.txt
cd ../JarvisApp && xcodegen generate
```

## Próximas etapas (não implementadas)

Wake word, HomePod/AirPlay, visão, Home Assistant, embeddings no RAG, MCP via HTTP.

## Licença dos modelos

Os modelos podem ter licenças próprias. O Kokoro é Apache 2.0; verifique os model
cards antes de redistribuir pesos ou vozes geradas.
