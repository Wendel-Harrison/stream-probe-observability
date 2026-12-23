# stream-probe-observability

[![CI](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml/badge.svg)](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Prometheus](https://img.shields.io/badge/prometheus-metrics-E6522C.svg?logo=prometheus&logoColor=white)](https://prometheus.io/)
[![Grafana](https://img.shields.io/badge/grafana-provisioned-F46800.svg?logo=grafana&logoColor=white)](https://grafana.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **Idioma / Language:** [English](README.md) | **Português (BR)**

**Monitor assíncrono de saúde de streams HLS e MPEG-DASH com inspeção real via `ffprobe`, métricas Prometheus, regras de alerta e dashboard Grafana provisionado via código (*Observability as Code*).**

---

## O Problema Real Resolvido

Em operações OTT 24x7 de vídeo ao vivo e VOD, monitoramentos HTTP simples deixam passar falhas silenciosas que derrubam a experiência do usuário final:

- **Live Stall (Manifesto Congelado):** O endpoint responde `HTTP 200 OK`, mas o `#EXT-X-MEDIA-SEQUENCE` (HLS) ou o `SegmentTimeline` (MPEG-DASH) para de avançar, causando buffering infinito nos players.
- **Erros em Segmentos na Origem/CDN:** O manifesto principal responde normalmente, enquanto os segmentos `.ts`, `.m4s` ou `.dash` retornam `HTTP 404/503` ou corpo vazio.
- **Degradação de Latência e Throughput:** Aumento gradual no tempo de download de segmentos causa *rebuffering* e quedas na escada ABR antes de uma indisponibilidade total.
- **Falhas Silenciosas de Mídia:** Perda de trilha de áudio, mudança inesperada de codec ou segmentos de inicialização fMP4/CMAF corrompidos — detectáveis apenas com inspeção de elementary streams via `ffprobe`.

O `stream-probe-observability` valida continuamente streams HLS e MPEG-DASH de ponta a ponta e sobe **Prometheus + alertas + Grafana já provisionados** com apenas um comando (`docker compose up -d`).

---

## Arquitetura

```mermaid
flowchart LR
    S["Streams Públicos HLS & MPEG-DASH\n(Live e VOD de Referência)"] --> P["stream-probe\n(Python Async · httpx · m3u8 · XML MPD)"]
    SIM["Simulador Local de Falhas HLS\n(Perfil Opcional Demo/Chaos)"] -.->|Stall / 503 / Latência| P
    P -->|Pipe init + segmento| FF["Inspetor ffprobe\n(Subprocesso Async + Cache TTL)"]
    FF --> P
    P -->|"/metrics :9108"| PR["Prometheus\n(+ 8 Regras de Alerta)"]
    PR --> G["Grafana :3000\n(Dashboard Provisionado)"]
    P -->|"/api/v1/status"| API["Snapshot JSON de Saúde"]
    P -->|"Logs JSONL Estruturados"| LOGS["Stdout / probe-events.jsonl"]
```

Para detalhes aprofundados sobre o algoritmo de detecção de *stall*, inspeção `ffprobe` via `pipe:0` em CMAF/fMP4 e suporte a MPEG-DASH `$Number$` e `SegmentTimeline`, consulte [docs/architecture.md](docs/architecture.md).

---

## Subindo o Ambiente em 1 Comando

> **Pré-requisitos:** Docker + Docker Compose (todos os alvos padrão são streams públicos e gratuitos — sem credenciais ou URLs privadas).

```bash
git clone https://github.com/Wendel-Harrison/stream-probe-observability.git
cd stream-probe-observability
docker compose up -d --build
```

Serviços disponíveis após ~15–20s:

| Serviço | URL | Credenciais / Observações |
| :--- | :--- | :--- |
| **NOC Web UI (estilo Touchstream)** | http://localhost:9108 | Barras de segmentos em tempo real, inspetor `ffprobe`, preview `hls.js`/`dash.js` e botões de chaos |
| **Dashboard Grafana** | http://localhost:3000 | `admin` / `admin` — abre automaticamente o **Stream Probe — HLS & MPEG-DASH Health Overview** + alertas ativos |
| **Prometheus & Alertas** | http://localhost:9090/alerts | Scrape a cada 10s + 8 regras de alerta ativas |
| **APIs JSON ao Vivo** | http://localhost:9108/api/v1/history | Resumo da frota, histórico de 60 segmentos, alertas e codecs `ffprobe` (`/api/v1/status` para snapshot) |
| **Métricas Prometheus** | http://localhost:9108/metrics | Exposição nativa Prometheus/OpenMetrics |
| **Healthcheck** | http://localhost:9108/healthz | Probes de liveness (`/healthz`) e readiness (`/readyz`) |

Valide toda a stack com o teste de fumaça incluso:

```bash
make smoke
```

---

## Executando Localmente (Sem Docker)

Requer Python 3.11+ e `ffprobe` (instalado com o FFmpeg):

```bash
make install
# Executa 1 ciclo completo de coleta e imprime o JSON consolidado:
make run-once

# Ou inicia o monitor contínuo na porta :9108:
make run
```

---

## Simulação de Falhas ao Vivo (Dispare Alertas em 30 Segundos)

Teste os alertas `StreamStalled`, `HttpErrorSpike`, `StreamDown` e `HighSegmentLatency` na prática usando o simulador HLS sintético (`scripts/simulate-fault.py`):

```bash
# 1. Sobe a stack completa + simulador local na porta 8089
make up-demo

# 2. Congela o #EXT-X-MEDIA-SEQUENCE para disparar o alerta StreamStalled
curl -X POST "http://localhost:8089/admin/mode?mode=stall"

# 3. Injeta erro HTTP 503 nos segmentos (dispara HttpErrorSpike e StreamDown)
curl -X POST "http://localhost:8089/admin/mode?mode=http503"

# 4. Injeta 2.5s de latência artificial nos segmentos (HighSegmentLatency)
curl -X POST "http://localhost:8089/admin/mode?mode=latency&delay=2.5"

# 5. Restaura o stream ao estado saudável
curl -X POST "http://localhost:8089/admin/mode?mode=healthy"
```

---

## Principais Decisões Técnicas

- **Inspeção `ffprobe` sem tráfego extra em CMAF/fMP4 e DASH:** Segmentos `.m4s` isolados não possuem o átomo `moov`. Quando a janela TTL do `ffprobe` (padrão 60s) vence, o probe busca o segmento de inicialização (`#EXT-X-MAP` ou `initialization` do MPD), concatena `init + segmento` em memória, envia via `stdin` para `ffprobe -i pipe:0` com timeout rígido e libera o buffer imediatamente.
- **Validação de Áudio Demuxado:** Em streams MPEG-DASH e HLS fMP4 (como o Apple Bipbop), o áudio fica em `AdaptationSet` ou playlist separada. O probe inspeciona vídeo e áudio separadamente e consolida os metadados, evitando falsos positivos no alerta `MissingAudioTrack`.
- **Diferenciação Live vs. VOD:** Streams estáticos (`#EXT-X-ENDLIST` ou `type="static"`) nunca são sinalizados como *stalled*.
- **Logs JSONL prontos para IA/Observabilidade:** Cada ciclo grava um evento JSON estruturado compatível com a ingestão do Projeto 3 (`stream-ops-ai-copilot`).

---

## Ecossistema de Portfólio em Engenharia de Streaming

Este repositório é o **Projeto 1 de 3** de uma plataforma modular de código aberto:

1. **`stream-probe-observability`** *(este repositório)* — Monitor assíncrono HLS/DASH, inspeção `ffprobe`, alertas Prometheus e Grafana as Code.
2. **`streaming-pipeline-devops`** *(próximo)* — Mini-headend completo em Docker (`MPEG-TS` → ABR `HLS/DASH` → Nginx Origin/Cache + API Node.js).
3. **`stream-ops-ai-copilot`** *(próximo)* — Servidor MCP + análise determinística de logs CDN/Origin + diagnóstico e post-mortem com IA.

---

## Licença

MIT — consulte [LICENSE](LICENSE).
