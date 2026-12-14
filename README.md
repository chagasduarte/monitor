# Monitor do servidor

Página que mostra, em tempo real (atualiza a cada 1 s):

- uso do processador (%)
- temperatura da CPU (°C)
- uso de memória (%)
- uso do armazenamento (%)
- **histórico** de tudo isso (padrão 30 dias), com gráficos de 1 h, 6 h, 24 h, 7 dias e 30 dias

## Como funciona

- `app.py`: servidor HTTP em Python. Uma thread lê os dados com a biblioteca `psutil` a cada segundo e envia para o navegador via **Server-Sent Events** (`/events`).
- `index.html`: a página, sem nenhuma biblioteca externa. Recebe os dados e desenha os cartões e os gráficos dos últimos 2 minutos.

Endpoints:

| Caminho      | O que retorna                       |
|--------------|-------------------------------------|
| `/`          | a página                            |
| `/events`    | fluxo em tempo real (SSE)           |
| `/api/stats` | a leitura mais recente, em JSON     |
| `/api/history?range=24h` | histórico (`1h`, `6h`, `24h`, `7d`, `30d`) |
| `/api/ports` | portas em uso e quem as usa, em JSON |

## Portas em uso

A seção "Portas em uso" lista o que está escutando no servidor (TCP) ou aberto (UDP), com o serviço dono de cada porta e se ela está exposta à rede (`0.0.0.0`, `::` ou IP da rede) ou só local (`127.0.0.1`).

Como o dono é descoberto, em ordem:

1. **Container Docker**: pelo nome, via API do Docker (socket montado em somente leitura no compose). Funciona também quando o dono do socket é o `docker-proxy`.
2. **Unidade systemd ou processo** (ex.: `ssh.service`): só com a opção abaixo ligada.
3. **"(provável)"**: sem ver o processo, deduz pelo número da porta (22 = ssh, 53 = dns…). É palpite, e vem marcado.
4. **desconhecido**.

Para isso o monitor roda com `network_mode: host` (precisa enxergar a rede do servidor), então a porta do painel passa a ser a do `PORT`, sem bloco `ports:`.

**Atenção:** montar o `docker.sock` dá ao container acesso à API do Docker, e `:ro` **não** restringe a API. Se não quiser isso, remova a linha do socket: as portas aparecem do mesmo jeito, mas containers saem como `docker-proxy`.

### Identificar processos do host (opcional)

Para mostrar `sshd`, `ssh.service` etc., o container precisa ler `/proc` dos processos do servidor. Descomente no `docker-compose.yml` as três linhas `pid: host`, `cap_add: [SYS_PTRACE]` e `security_opt: ['apparmor=unconfined']`. Isso **reduz o isolamento do container** (o AppArmor padrão do Docker bloqueia essa leitura), então só ligue se for aceitável no seu servidor.

## Histórico

A cada minuto o app grava no SQLite a **média** das leituras (e o **pico** de CPU e temperatura). Registros mais antigos que `RETENTION_DAYS` são apagados. Com 1 registro por minuto, 30 dias ocupam poucos MB.

No Docker o banco fica em `./data/monitor.db` (pasta ao lado do `docker-compose.yml`), então sobrevive a rebuilds. Sem Docker, fica em `monitor.db` ao lado do `app.py`.

Para apagar o histórico, pare o monitor e remova o arquivo `monitor.db`.

## Deploy automático (CI/CD)

A cada push na `main`, o workflow `.github/workflows/deploy.yml` gera a imagem (amd64 e arm64) e publica em `ghcr.io/chagasduarte/monitor` (tags `latest` e `sha-xxxxxxx`). No servidor, o Watchtower (definido no `docker-compose.yml`) confere a cada 5 min e recria o container quando há imagem nova.

Primeira vez no servidor: baixe só o `docker-compose.yml`, rode `docker compose up -d`, e pronto.

## Rodar com Docker (recomendado)

```bash
cd monitor
docker compose up -d --build
```

Acesse `http://IP-DO-SERVIDOR:8090`.

Se a porta 8090 estiver ocupada, troque o número da esquerda em `docker-compose.yml` (ex.: `'8091:8090'`).

Ver logs: `docker compose logs -f`
Atualizar depois de mudar o código: `docker compose up -d --build`

## Rodar sem Docker

```bash
sudo apt install python3-psutil
python3 app.py
```

## Configuração (variáveis de ambiente)

| Variável    | Padrão | Para que serve                                   |
|-------------|--------|--------------------------------------------------|
| `PORT`      | 8090   | porta HTTP                                       |
| `DISK_PATH` | `/`    | disco medido (no Docker é `/host`, o disco real) |
| `INTERVAL`  | 1      | segundos entre leituras                          |
| `DB_PATH`   | `./monitor.db` | arquivo do histórico (Docker: `/data/monitor.db`) |
| `SAVE_EVERY`| 60     | segundos entre registros salvos                  |
| `RETENTION_DAYS` | 30 | dias de histórico mantidos                       |

## Temperatura aparece "Sensor não encontrado"

Os sensores ficam em `/sys/class/hwmon`. Confira no servidor:

```bash
sudo apt install lm-sensors
sudo sensors-detect --auto
sensors
```

Se o `sensors` mostrar a temperatura e o monitor não, me envie a saída de:

```bash
python3 -c "import psutil; print(psutil.sensors_temperatures())"
```

O app reconhece `coretemp` (Intel), `k10temp`/`zenpower` (AMD), `cpu_thermal` (ARM/Raspberry Pi) e `acpitz`. Para outro chip, adicione o nome dele em `SENSOR_PREFS`, no `app.py`.
