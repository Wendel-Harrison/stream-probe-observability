<p align="left">
  <img src="src/stream_probe/static/logo.svg" alt="Logo Stream Probe" width="56" height="56" />
</p>

# stream-probe-observability

[![CI](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml/badge.svg)](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Prometheus](https://img.shields.io/badge/prometheus-metrics-E6522C.svg?logo=prometheus&logoColor=white)](https://prometheus.io/)
[![Grafana](https://img.shields.io/badge/grafana-provisioned-F46800.svg?logo=grafana&logoColor=white)](https://grafana.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **Idioma / Language:** [English](README.md) | **Português (BR)**

**Monitor sintético assíncrono de streams HLS e MPEG-DASH com interface web operacional inspirada no Touchstream (barras de segmentos em tempo real, preview `hls.js`/`dash.js` e controles de falhas), inspeção real via `ffprobe` e Observability as Code (Prometheus + Grafana).**

---

## O Problema Real Resolvido

Em operações OTT 24x7 de vídeo ao vivo, monitoramentos HTTP simples deixam passar falhas silenciosas que derrubam a experiência do espectador:

- **Live Stall (Manifesto Congelado):** o servidor responde `HTTP 200 OK`, mas o `#EXT-X-MEDIA-SEQUENCE` (HLS) ou o `SegmentTimeline` (MPEG-DASH) para de avançar, deixando players presos em buffering infinito.
- **Erros em Segmentos na Origem/CDN:** o manifesto principal carrega normalmente, enquanto segmentos `.ts`, `.m4s`, `.m4v` ou `.dash` retornam `HTTP 404/503` ou corpo vazio.
- **Degradação de Latência e Throughput:** aumento no tempo de download de segmentos provoca *rebuffering* e quedas na escada ABR antes de uma indisponibilidade total.
- **Falhas Silenciosas de Mídia:** ausência de trilha de áudio, mudança inesperada de codec ou segmentos de inicialização fMP4/CMAF corrompidos — detectáveis apenas via `ffprobe`.

O `stream-probe-observability` monitora streams HLS e MPEG-DASH de ponta a ponta e entrega **Web UI operacional própria**, **8 regras de alerta no Prometheus** e **dashboard Grafana provisionado** em um único `docker compose up -d`.

---

## Arquitetura

```mermaid
flowchart LR
    S["Streams Live HLS & MPEG-DASH\n(Alvos Públicos + Override Local)"] --> P["stream-probe\n(Python Async · httpx · m3u8 · XML MPD)"]
    SIM["Simulador Local de Falhas HLS :8089\n(Loop RFC 8216 · Stall / 503 / Latência)"] -.->|HLS Live Sintético| P
    P -->|Pipe init + segmento| FF["Inspetor ffprobe\n(Subprocesso Async + Cache TTL)"]
    FF --> P
    P -->|"/ :9108 (HTML/CSS/JS)\n/api/v1/history · /api/v1/simulator/*"| UI["Web UI Operacional\n(Barras de Segmentos · hls.js / dash.js · Chaos)"]
    UI -.->|Injeção de falha em 1 clique| SIM
    P -->|"/metrics :9108"| PR["Prometheus :9090\n(+ 8 Regras de Alerta)"]
    PR --> G["Grafana :3000\n(Dashboard Provisionado + Alertas Ativos)"]
    P -->|"Logs JSONL Estruturados"| LOGS["Stdout / probe-events.jsonl"]
```

Para detalhes aprofundados sobre detecção de *stall*, inspeção `ffprobe` via `pipe:0` em CMAF/fMP4, resolução LL-DASH e ring buffer da Web UI, consulte [docs/architecture.md](docs/architecture.md).

---

## Interface Web Operacional (`http://localhost:9108/`)

Servida diretamente pelo `stream-probe` sem nenhum container adicional ou etapa de build frontend:

- **Timeline de Segmentos (estilo Touchstream):** exibe uma faixa horizontal de 60 ciclos por stream (mais antigo à esquerda → *live edge* à direita), diferenciando visualmente **Healthy** (verde), **Slow ≥ 1.5s** (âmbar), **Live Stall** (laranja listrado diagonal) e **HTTP / Timeout** (vermelho) por cor, altura e padrão visual.
- **Tooltip Detalhado por Segmento:** passar o mouse ou navegar por teclado sobre qualquer barra exibe horário UTC exato, sequência (`#EXT-X-MEDIA-SEQUENCE` / índice DASH), status HTTP do manifesto e segmento, latências, tamanho em KB, throughput e mensagem de erro.
- **Stream Inspector + Preview ao Vivo:** clique em qualquer stream para visualizar o gráfico SVG de latência (Segmento vs. Manifesto com linha de 1.5s e pontos de anomalia), metadados completos do `ffprobe`, log dos últimos ciclos e um **player sob demanda (`hls.js` e `dash.js`)** com seletor **`Stable (10s)` / `LL-DASH`** para streams MPEG-DASH.
- **Controles Integrados do Simulador de Falhas:** no perfil `demo`, injete `Healthy`, `Inject stall`, `Inject HTTP 503` ou `Latency 2.5 s` direto pela página e veja as barras mudarem de cor e o banner de incidentes disparar ao vivo.
- **Design Claro e Focado em Operação:** tema claro limpo (`Inter` com `tabular-nums`), logo vetorial e favicon dedicados, filtros sincronizados na URL, botão **Pause / Resume** (com pausa automática em abas ocultas), navegação por teclado e suporte a `prefers-reduced-motion`.

---

## Subindo o Ambiente em 1 Comando

> **Pré-requisitos:** Docker + Docker Compose (todos os alvos versionados são públicos e gratuitos — zero credenciais ou URLs privadas).

```bash
git clone https://github.com/Wendel-Harrison/stream-probe-observability.git
cd stream-probe-observability

# Stack padrão (Web UI + Prometheus + Grafana):
make up

# Ou modo demo completo (+ simulador sintético HLS na porta :8089):
make up-demo
```

Serviços disponíveis após ~10–15s:

| Serviço | URL | Observações |
| :--- | :--- | :--- |
| **Stream Probe Web UI** | http://localhost:9108 | Barras de segmentos ao vivo, inspetor `ffprobe`, preview `hls.js`/`dash.js` e controles de chaos |
| **Dashboard Grafana** | http://localhost:3000 | `admin` / `admin` — abre automaticamente o **Stream Probe — HLS & MPEG-DASH Health Overview** + alertas ativos |
| **Prometheus & Alertas** | http://localhost:9090/alerts | Scrape a cada 10s + 8 regras de alerta ativas |
| **APIs JSON ao Vivo** | http://localhost:9108/api/v1/history | Histórico de 60 ciclos, alertas ativos e codecs `ffprobe` (`/api/v1/status` para snapshot) |
| **Métricas Prometheus** | http://localhost:9108/metrics | Exposição nativa Prometheus/OpenMetrics |
| **Healthcheck** | http://localhost:9108/healthz | Probes de liveness (`/healthz`) e readiness (`/readyz`) |

Valide toda a stack com o smoke test incluso:

```bash
make smoke
```

---

## Simulação de Falhas ao Vivo (Dispare Alertas em 30 Segundos)

Com `make up-demo` em execução, use os botões de **Fault simulator** em `http://localhost:9108/` ou execute via `curl`:

```bash
# 1. Congela o #EXT-X-MEDIA-SEQUENCE para disparar StreamStalled
curl -X POST "http://localhost:8089/admin/mode?mode=stall"

# 2. Injeta erro HTTP 503 nos segmentos (dispara HttpErrorSpike e StreamDown)
curl -X POST "http://localhost:8089/admin/mode?mode=http503"

# 3. Injeta 2.5s de latência artificial nos segmentos (HighSegmentLatency)
curl -X POST "http://localhost:8089/admin/mode?mode=latency&delay=2.5"

# 4. Restaura o stream ao estado saudável
curl -X POST "http://localhost:8089/admin/mode?mode=healthy"
```

---

## Adicionando Streams Locais/Privados com Segurança (Sem Risco de NDA)

Os alvos públicos ficam em [config/targets.yaml](config/targets.yaml). Para monitorar streams internos, de homologação ou laboratoriais sem nunca commitar URLs privadas no GitHub, crie um arquivo **`config/targets.local.yaml`** (já ignorado pelo `.gitignore` e `.dockerignore`):

```yaml
streams:
  - name: "meu-canal-live"
    url: "https://cdn-exemplo.net/live/canal/manifest.mpd"
    protocol: "auto"           # hls | dash | auto
    stream_type: "live"        # live | vod | auto
    enabled: true
    probe_interval_seconds: 10
    stall_threshold_seconds: 20
```

O `docker-compose.yml` já define `PROBE_EXTRA_CONFIG_PATH=/app/config/targets.local.yaml` e mescla automaticamente os alvos locais com `config/targets.yaml` na inicialização.

---

## Executando Localmente (Sem Docker)

Requer Python 3.11+ e `ffprobe` (instalado com o FFmpeg):

```bash
make install
# Executa 1 ciclo completo e imprime o JSON consolidado:
make run-once

# Ou sobe a Web UI + exporter Prometheus localmente em http://localhost:9108:
make run
```

---

## Principais Decisões Técnicas

- **Inspeção `ffprobe` sem tráfego extra em CMAF/fMP4 e DASH:** segmentos `.m4s`/`.m4v` isolados não possuem o átomo `moov`. Quando a janela TTL do `ffprobe` (60s) vence, o probe busca o segmento de inicialização (`#EXT-X-MAP` ou `initialization`), concatena `init + segmento` em memória, envia via `stdin` para `ffprobe -i pipe:0` com timeout rígido e libera o buffer imediatamente.
- **Casos reais de LL-DASH e HLS:** suporte a `#EXT-X-BYTERANGE` (`HTTP 206`), validação de áudio demuxado (merge de metadados vídeo + áudio no `ffprobe`), filtro de `AdaptationSet` de thumbnails (`image/jpeg`) e *trick-mode* fora da contagem ABR de vídeo, e cálculo incremental de sequência em `SegmentTimeline` (`$Time$`).
- **Simulador HLS contínuo RFC 8216:** pré-gera 8 segmentos de 2s alinhados em keyframes IDR (16s de PTS monotônico) com `#EXT-X-DISCONTINUITY` e `#EXT-X-DISCONTINUITY-SEQUENCE` exatos, permitindo reprodução contínua no `hls.js`, Safari e VLC sem travamentos de buffer.
- **Logs JSONL prontos para IA/Observabilidade:** cada ciclo grava um evento JSON estruturado compatível com a ingestão do Projeto 3 (`stream-ops-ai-copilot`).

---

## Ecossistema de Portfólio em Engenharia de Streaming

Este repositório é o **Projeto 1 de 3** de uma plataforma modular de código aberto:

1. **`stream-probe-observability`** *(este repositório)* — Monitor assíncrono HLS/DASH, Web UI operacional, inspeção `ffprobe`, alertas Prometheus e Grafana as Code.
2. **`streaming-pipeline-devops`** *(próximo)* — Mini-headend completo em Docker (`MPEG-TS` → ABR `HLS/DASH` → Nginx Origin/Cache + API Node.js).
3. **`stream-ops-ai-copilot`** *(próximo)* — Servidor MCP + análise determinística de logs CDN/Origin + diagnóstico e post-mortem com IA.

---

## Licença

MIT — consulte [LICENSE](LICENSE).
