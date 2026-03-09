# onload_exporter

Prometheus exporter for AMD/Xilinx Onload metrics.
Collects stack stats and socket fields from `onload_stackdump` or ORM JSON,
aggregated per trade with low-cardinality labels.

## Setup

```bash
systemctl daemon-reload
systemctl enable --now onload_exporter
```

Test:

```bash
curl -s http://127.0.0.1:9109/metrics
```

## Flags

```bash
onload_exporter.py --help
```

| Flag              | Default   | Description                                |
| ----------------- | --------- | ------------------------------------------ |
| `--listen`        | `0.0.0.0` | Listen address                             |
| `--port`          | `9109`    | Listen port                                |
| `--cache-seconds` | `5`       | Metrics cache duration in seconds          |
| `--cmd-timeout`   | `8`       | Command timeout in seconds                 |
| `--prefer-orm`    | off       | Prefer orm_json if available               |
| `--no-orm`        | off       | Disable ORM and force stackdump parsing    |
| `--debug`         | off       | Print extra startup info to stderr         |

## Key metrics

Stack-level stats per trade:

```
onload_stack_stat_total{trade="...",stat="listen_drops|memory_pressure_drops|udp_rx_no_match_drops|..."}
```

Socket counts aggregated by trade/proto/kind:

```
onload_socket_count{trade="...",proto="TCP|UDP",kind="socket"}
```

Per-socket gauge fields (summed):

```
onload_socket_field_sum{trade="...",proto="TCP|UDP",kind="socket",field="rcvbuf|sndbuf|q_pkts|..."}
```

Per-socket counter fields (summed):

```
onload_socket_field_total{trade="...",proto="TCP|UDP",kind="socket",field="tot_pkts|oflow_drop|mem_drop|eagain|..."}
```

Active socket connection endpoints (info metric, one sample per unique connection, value=1):

```
onload_socket_info{trade="...",proto="TCP|UDP",lcl_addr="...",lcl_port="...",rmt_addr="...",rmt_port="..."}
```

Exporter self-metrics:

```
onload_exporter_build_info{name="onload_exporter",version="..."}
onload_exporter_scrapes_total
onload_exporter_collect_duration_seconds
onload_exporter_collect_success
onload_exporter_collect_errors_total
onload_exporter_collect_method{method="stackdump|orm_json|failed"}
```

## Field reference

### Socket info labels (`onload_socket_info`)

One sample per unique active connection endpoint. Available from the stackdump backend only.

| Label      | Description                                                 |
| ---------- | ----------------------------------------------------------- |
| `trade`    | Trade name (4th component of the process working directory) |
| `proto`    | Protocol: `TCP` or `UDP`                                    |
| `lcl_addr` | Local IP address                                            |
| `lcl_port` | Local port number                                           |
| `rmt_addr` | Remote IP address (`0.0.0.0` if unconnected)                |
| `rmt_port` | Remote port number (`0` if unconnected)                     |

### Socket fields (`onload_socket_field_sum` / `onload_socket_field_total`)

Gauge fields (reported via `onload_socket_field_sum`, summed across sockets per trade):

| Field          | Description                                           |
| -------------- | ----------------------------------------------------- |
| `rcvbuf`       | Receive buffer size in bytes (`SO_RCVBUF`)            |
| `sndbuf`       | Send buffer size in bytes (`SO_SNDBUF`)               |
| `rcvtimeo_ms`  | Receive timeout in milliseconds (`SO_RCVTIMEO`)       |
| `sndtimeo_ms`  | Send timeout in milliseconds (`SO_SNDTIMEO`)          |
| `q_pkts`       | Packets currently queued in the receive queue          |
| `q_max_pkts`   | High watermark of packets in the receive queue         |

Counter fields (reported via `onload_socket_field_total`, summed across sockets per trade):

| Field          | Description                                           |
| -------------- | ----------------------------------------------------- |
| `tot_pkts`     | Total packets received on the socket                  |
| `rx_wake`      | Times receive path woke a waiting thread              |
| `rx_errno`     | Receive-path errors                                   |
| `tx_errno`     | Transmit-path errors                                  |
| `so_errr`      | Pending socket errors (`SO_ERROR`)                    |
| `oflow_drop`   | Packets dropped due to receive queue overflow         |
| `mem_drop`     | Packets dropped due to memory pressure                |
| `eagain`       | `EAGAIN` / would-block returns                        |
| `pktinfo`      | `IP_PKTINFO` ancillary messages delivered             |
| `reap`         | Times socket buffers were reaped under pressure       |

### Stack stats (`onload_stack_stat_total`)

All stack stats are counters, reported per trade.
Descriptions sourced from OpenOnload `stats_def.h` / `more_stats_def.h`.

| Stat                                | Description                                                    |
| ----------------------------------- | -------------------------------------------------------------- |
| `u_polls`                           | Times event queue was polled from user-level                   |
| `k_polls`                           | Times event queue was polled from kernel                       |
| `rx_evs`                            | RX events handled (not always 1:1 with packets)                |
| `tx_evs`                            | TX events handled (not always 1:1 with packets)                |
| `periodic_polls`                    | Times periodic timer polled for events                         |
| `deferred_polls`                    | Times poll was deferred to lock holder                         |
| `interrupts`                        | Total interrupts received                                      |
| `interrupt_polls`                   | Times an interrupt polled for network events                   |
| `interrupt_evs`                     | Network events handled in interrupt context                    |
| `interrupt_wakes`                   | Times an interrupt woke one or more processes                  |
| `interrupt_primes`                  | Times interrupts were re-enabled from another interrupt        |
| `interrupt_no_events`               | Times an interrupt found no network events                     |
| `interrupt_lock_contends`           | Times an interrupt could not lock the stack                    |
| `interrupt_budget_limited`          | Times interrupt handler was limited by NAPI budget             |
| `timeout_interrupt_polls`           | Times timeout interrupt polled for network events              |
| `timeout_interrupt_evs`             | Network events handled in timeout interrupts                   |
| `timeout_interrupt_wakes`           | Times timeout interrupt woke one or more processes             |
| `timeout_interrupt_no_events`       | Times timeout interrupt found no network events                |
| `timeout_interrupt_lock_contends`   | Times timeout interrupt could not lock the stack               |
| `listen_drops`                      | TCP connections dropped due to full listen/accept queue        |
| `memory_pressure_enter`             | Times stack entered memory pressure state                      |
| `memory_pressure_exit_poll`         | Times stack exited memory pressure via poll                    |
| `memory_pressure_exit_recv`         | Times stack exited memory pressure via recv                    |
| `memory_pressure_drops`             | Packets dropped due to memory pressure                         |
| `tcp_memory_pressures`              | Times TCP entered memory pressure (MIB counter)                |
| `pio_pkts`                          | Times PIO was used to send a packet                            |
| `no_pio_err`                        | Times PIO was not used due to an error                         |
| `udp_has_recvq`                     | UDP sockets with data waiting in receive queue                 |
| `udp_recvq_pkts`                    | Packets waiting in UDP receive queues                          |
| `udp_has_sendq`                     | UDP sockets with data waiting in send queue                    |
| `udp_sendq_bytes`                   | Bytes waiting in UDP send queues                               |
| `udp_rx_no_match_drops`             | UDP packets arrived but matched no socket                      |
| `udp_tot_recv_drops_ul`             | Total UDP packets dropped at user level                        |

## Prometheus scrape config

```yaml
scrape_configs:
  - job_name: onload
    static_configs:
      - targets: ["<hostname>:9109"]
```
