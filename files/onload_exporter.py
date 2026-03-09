#!/usr/bin/env python3
"""
onload_exporter - Prometheus exporter for AMD/Xilinx Onload metrics.

Listens on :9109/metrics by default. Supports ORM JSON and onload_stackdump.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Dict, List, Optional, Tuple, Any


EXPORTER_NAME = "onload_exporter"
EXPORTER_VERSION = "1.2.0"

DEFAULT_LISTEN = "0.0.0.0"
DEFAULT_PORT = 9109
DEFAULT_CACHE_SECONDS = 5
DEFAULT_CMD_TIMEOUT = 8

# Commands
CMD_STACKDUMP = "/usr/bin/onload_stackdump"
CMD_PWDX = "/usr/bin/pwdx"
CMD_ORM_JSON = "/usr/bin/orm_json"

STACK_FIELDS = [
    "rx_wake",
    "rcvbuf",
    "sndbuf",
    "rcvtimeo_ms",
    "sndtimeo_ms",
    "rx_errno",
    "tx_errno",
    "so_errr",
    "q_pkts",
    "reap",
    "tot_pkts",
    "oflow_drop",
    "mem_drop",
    "eagain",
    "pktinfo",
    "q_max_pkts",
]

STAT_FIELDS = [
    "deferred_polls",
    "interrupt_budget_limited",
    "interrupt_evs",
    "interrupt_lock_contends",
    "interrupt_no_events",
    "interrupt_polls",
    "interrupt_primes",
    "interrupts",
    "interrupt_wakes",
    "k_polls",
    "listen_drops",
    "memory_pressure_drops",
    "memory_pressure_enter",
    "memory_pressure_exit_poll",
    "memory_pressure_exit_recv",
    "no_pio_err",
    "periodic_polls",
    "pio_pkts",
    "rx_evs",
    "tx_evs",
    "tcp_memory_pressures",
    "timeout_interrupt_evs",
    "timeout_interrupt_lock_contends",
    "timeout_interrupt_no_events",
    "timeout_interrupt_polls",
    "timeout_interrupt_wakes",
    "udp_has_recvq",
    "udp_has_sendq",
    "udp_recvq_pkts",
    "udp_rx_no_match_drops",
    "udp_sendq_bytes",
    "udp_tot_recv_drops_ul",
    "u_polls",
]

STACK_HEAD_RE = re.compile(
    r"^(UDP|TCP)\s+(\d+):(\d+)\s+lcl=(\S+):(\d+)\s+rmt=(\S+):(\d+)")
STACK_END_RE = re.compile(r"^-+$")


def now_monotonic() -> float:
    return time.monotonic()


def sanitize_label_value(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"[\x00-\x1f\x7f]+", "_", s)
    s = re.sub(r"\s+", "_", s)
    return s[:128] if len(s) > 128 else s


def run_cmd(cmd: List[str], timeout_s: int) -> Tuple[int, str, str]:
    """
    Runs a command safely with timeout. Returns (rc, stdout, stderr).
    """
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
            check=False,
            text=True,
        )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        return 124, (e.stdout or ""), (e.stderr or f"timeout after {timeout_s}s")
    except Exception as e:
        return 127, "", f"{type(e).__name__}: {e}"


class MetricFamily:
    __slots__ = ("name", "mtype", "help", "samples")

    def __init__(self, name: str, mtype: str, help_text: str):
        self.name = name
        self.mtype = mtype
        self.help = help_text
        self.samples: List[Tuple[Dict[str, str], float]] = []

    def add(self, labels: Dict[str, str], value: float) -> None:
        self.samples.append((labels, float(value)))


class MetricsRegistry:
    def __init__(self):
        self._families: Dict[str, MetricFamily] = {}

    def family(self, name: str, mtype: str, help_text: str) -> MetricFamily:
        mf = self._families.get(name)
        if mf is None:
            mf = MetricFamily(name, mtype, help_text)
            self._families[name] = mf
        return mf

    def render_openmetrics(self) -> str:
        lines: List[str] = []
        for name in sorted(self._families.keys()):
            mf = self._families[name]
            lines.append(f"# HELP {mf.name} {mf.help}")
            lines.append(f"# TYPE {mf.name} {mf.mtype}")
            for labels, value in mf.samples:
                if labels:
                    parts = []
                    for k in sorted(labels.keys()):
                        v = labels[k]
                        v = v.replace("\\", "\\\\").replace(
                            "\n", "\\n").replace('"', '\\"')
                        parts.append(f'{k}="{v}"')
                    lines.append(f"{mf.name}{{{','.join(parts)}}} {value}")
                else:
                    lines.append(f"{mf.name} {value}")
        lines.append("# EOF")
        return "\n".join(lines) + "\n"


class OnloadCollector:
    """
    Collector that produces low-cardinality metrics from Onload.

    Data model:
    - Stack/global stats: onload_stack_stat_total{stat="..."}
    - Socket/session aggregates: onload_socket_*{trade="...", proto="TCP|UDP", kind="socket"}
    """

    def __init__(
        self,
        cmd_timeout_s: int,
        prefer_orm: bool,
        debug: bool = False,
    ):
        self.cmd_timeout_s = cmd_timeout_s
        self.prefer_orm = prefer_orm
        self.debug = debug

    def collect(self) -> Tuple[MetricsRegistry, Dict[str, Any]]:
        """
        Returns (registry, meta), where meta includes collection method and errors.
        """
        reg = MetricsRegistry()
        meta: Dict[str, Any] = {"method": None, "errors": []}

        if self.prefer_orm and os.path.exists(CMD_ORM_JSON) and os.access(CMD_ORM_JSON, os.X_OK):
            ok = self._collect_from_orm_json(reg, meta)
            if ok:
                meta["method"] = "orm_json"
                return reg, meta

        ok = self._collect_from_stackdump(reg, meta)
        meta["method"] = "stackdump" if ok else (
            meta.get("method") or "failed")
        return reg, meta

    def _collect_from_orm_json(self, reg: MetricsRegistry, meta: Dict[str, Any]) -> bool:
        """Best-effort ORM JSON collection. Falls back to stackdump on failure."""
        rc, out, err = run_cmd([CMD_ORM_JSON], timeout_s=self.cmd_timeout_s)
        if rc != 0 or not out.strip():
            meta["errors"].append(f"orm_json rc={rc} err={err.strip()[:200]}")
            return False

        try:
            payload = json.loads(out)
        except Exception as e:
            meta["errors"].append(
                f"orm_json parse error: {type(e).__name__}: {e}")
            return False

        global_stats = self._find_first_dict_with_keys(payload, STAT_FIELDS)
        sessions = self._find_first_list_of_dicts_with_any_keys(
            payload, STACK_FIELDS)

        if not global_stats and not sessions:
            meta["errors"].append(
                "orm_json: schema not recognized (no stats/sessions found)")
            return False

        if global_stats:
            mf = reg.family(
                "onload_stack_stat_total",
                "counter",
                "Onload stack/global stats (as reported by Onload/ORM).",
            )
            for k, v in global_stats.items():
                if k in STAT_FIELDS and self._is_number(v):
                    mf.add({"stat": k}, float(v))

        if sessions:
            self._export_session_aggregates(reg, sessions=sessions, meta=meta)

        return True

    def _collect_from_stackdump(self, reg: MetricsRegistry, meta: Dict[str, Any]) -> bool:
        if not os.path.exists(CMD_STACKDUMP) or not os.access(CMD_STACKDUMP, os.X_OK):
            meta["errors"].append(f"missing executable: {CMD_STACKDUMP}")
            return False

        stacks: Dict[str, Dict[str, str]] = {}
        pids_to_trade: Dict[str, str] = {}

        rc, out, err = run_cmd([CMD_STACKDUMP], timeout_s=self.cmd_timeout_s)
        if rc != 0:
            meta["errors"].append(
                f"onload_stackdump rc={rc} err={err.strip()[:200]}")
            return False

        for line in out.splitlines():
            if not line or line.startswith("#"):
                continue
            ls = line.strip().split()
            if not ls:
                continue
            stack_id = ls[0]
            pid = ls[-1]
            if pid == "-" or not pid.isdigit():
                continue
            trade = pids_to_trade.get(pid)
            if trade is None:
                trade = self._trade_from_pwdx(pid, meta)
                pids_to_trade[pid] = trade
            stacks[stack_id] = {"pid": pid, "trade": trade}

        trade_stats: Dict[str, Dict[str, float]] = {}
        sessions: List[Dict[str, Any]] = []

        for stack_id, base in stacks.items():
            rc, out, err = run_cmd(
                [CMD_STACKDUMP, stack_id, "lots"], timeout_s=self.cmd_timeout_s)
            if rc != 0:
                meta["errors"].append(
                    f"stackdump lots stack={stack_id} rc={rc} err={err.strip()[:120]}")
                continue

            trade = base["trade"]
            if trade not in trade_stats:
                trade_stats[trade] = {}

            in_session = False
            current: Optional[Dict[str, Any]] = None

            for raw in out.splitlines():
                line = raw.strip()

                m = STACK_HEAD_RE.search(line)
                if m:
                    in_session = True
                    current = {
                        "trade": trade,
                        "pid": base["pid"],
                        "proto": m.group(1),
                        "kind": "socket",
                        "lcl_addr": m.group(4),
                        "lcl_port": m.group(5),
                        "rmt_addr": m.group(6),
                        "rmt_port": m.group(7),
                    }
                    continue

                if in_session and STACK_END_RE.match(line):
                    if current is not None:
                        sessions.append(current)
                    in_session = False
                    current = None
                    continue

                if in_session and current is not None:
                    for field in STACK_FIELDS:
                        fm = re.search(rf"{re.escape(field)}=(\d+)", line)
                        if fm:
                            current[field] = float(fm.group(1))
                    continue

                if not in_session:
                    for field in STAT_FIELDS:
                        fm = re.search(rf"^{re.escape(field)}:\s*(\d+)", line)
                        if fm:
                            trade_stats[trade][field] = (
                                trade_stats[trade].get(field, 0.0) + float(fm.group(1)))

        mf = reg.family(
            "onload_stack_stat_total",
            "counter",
            "Onload stack/global stats (as reported by onload_stackdump).",
        )
        for trade, stats in trade_stats.items():
            for k, v in stats.items():
                mf.add({"trade": trade, "stat": k}, v)

        if sessions:
            self._export_session_aggregates(reg, sessions=sessions, meta=meta)

        return True

    def _trade_from_pwdx(self, pid: str, meta: Dict[str, Any]) -> str:
        """Resolve PID to trade name via pwdx (4th path component)."""
        if not os.path.exists(CMD_PWDX) or not os.access(CMD_PWDX, os.X_OK):
            return "unknown"

        rc, out, err = run_cmd([CMD_PWDX, pid], timeout_s=self.cmd_timeout_s)
        if rc != 0 or ":" not in out:
            if len(meta["errors"]) < 20:
                meta["errors"].append(
                    f"pwdx pid={pid} rc={rc} err={err.strip()[:120]}")
            return "unknown"

        path = out.split(":", 1)[1].strip()
        parts = path.split("/")
        trade = parts[3] if len(parts) > 3 and parts[3] else "unknown"
        return sanitize_label_value(trade) or "unknown"

    def _export_session_aggregates(self, reg: MetricsRegistry, sessions: List[Dict[str, Any]], meta: Dict[str, Any]) -> None:
        # Emit one info sample per unique connection endpoint combination.
        # Value is always 1 (info pattern); deduplication handles UDP listeners
        # that may appear multiple times with identical endpoints.
        mf_info = reg.family(
            "onload_socket_info",
            "gauge",
            "Active Onload socket endpoints (info metric, value=1 per unique connection).",
        )
        seen_endpoints: set = set()
        for s in sessions:
            if "lcl_addr" not in s:
                continue
            trade = sanitize_label_value(str(s.get("trade", "unknown"))) or "unknown"
            key = (
                trade,
                str(s.get("proto", "UNK")),
                str(s["lcl_addr"]),
                str(s["lcl_port"]),
                str(s.get("rmt_addr", "")),
                str(s.get("rmt_port", "")),
            )
            if key not in seen_endpoints:
                seen_endpoints.add(key)
                mf_info.add(
                    {
                        "trade": key[0],
                        "proto": key[1],
                        "lcl_addr": key[2],
                        "lcl_port": key[3],
                        "rmt_addr": key[4],
                        "rmt_port": key[5],
                    },
                    1.0,
                )

        groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for s in sessions:
            trade = sanitize_label_value(
                str(s.get("trade", "unknown"))) or "unknown"
            proto = str(s.get("proto", "UNK"))
            kind = str(s.get("kind", "socket"))
            key = (trade, proto, kind)
            groups.setdefault(key, []).append(s)

        mf_count = reg.family(
            "onload_socket_count",
            "gauge",
            "Number of Onload sockets/sessions aggregated by trade/proto/kind.",
        )
        mf_sum = reg.family(
            "onload_socket_field_sum",
            "gauge",
            "Sum of selected per-socket fields aggregated by trade/proto/kind.",
        )

        mf_total = reg.family(
            "onload_socket_field_total",
            "counter",
            "Total (cumulative) selected per-socket fields aggregated by trade/proto/kind (best-effort).",
        )

        likely_totals = {
            "rx_errno",
            "tx_errno",
            "so_errr",
            "tot_pkts",
            "oflow_drop",
            "mem_drop",
            "eagain",
            "pktinfo",
            "reap",
            "rx_wake",
        }
        likely_gauges = {
            "rcvbuf",
            "sndbuf",
            "rcvtimeo_ms",
            "sndtimeo_ms",
            "q_pkts",
            "q_max_pkts",
        }

        for (trade, proto, kind), lst in groups.items():
            labels = {"trade": trade, "proto": proto, "kind": kind}
            mf_count.add(labels, float(len(lst)))

            sums_g: Dict[str, float] = {}
            sums_t: Dict[str, float] = {}

            for s in lst:
                for f in likely_gauges:
                    if f in s and self._is_number(s[f]):
                        sums_g[f] = sums_g.get(f, 0.0) + float(s[f])
                for f in likely_totals:
                    if f in s and self._is_number(s[f]):
                        sums_t[f] = sums_t.get(f, 0.0) + float(s[f])

            for f, v in sums_g.items():
                mf_sum.add({**labels, "field": f}, v)
            for f, v in sums_t.items():
                mf_total.add({**labels, "field": f}, v)

    @staticmethod
    def _is_number(x: Any) -> bool:
        return isinstance(x, (int, float)) and not isinstance(x, bool)

    @staticmethod
    def _find_first_dict_with_keys(obj: Any, keys: List[str]) -> Optional[Dict[str, Any]]:
        want = set(keys)

        def rec(o: Any) -> Optional[Dict[str, Any]]:
            if isinstance(o, dict):
                inter = want.intersection(o.keys())
                if len(inter) >= max(3, min(10, len(want) // 4)):
                    return o
                for v in o.values():
                    r = rec(v)
                    if r is not None:
                        return r
            elif isinstance(o, list):
                for it in o:
                    r = rec(it)
                    if r is not None:
                        return r
            return None

        return rec(obj)

    @staticmethod
    def _find_first_list_of_dicts_with_any_keys(obj: Any, keys: List[str]) -> Optional[List[Dict[str, Any]]]:
        want = set(keys)

        def looks_like_session_dict(d: Dict[str, Any]) -> bool:
            return bool(want.intersection(d.keys()))

        def rec(o: Any) -> Optional[List[Dict[str, Any]]]:
            if isinstance(o, list):
                dicts = [it for it in o if isinstance(it, dict)]
                if dicts and sum(1 for d in dicts if looks_like_session_dict(d)) >= max(1, len(dicts) // 2):
                    return dicts
                for it in o:
                    r = rec(it)
                    if r is not None:
                        return r
            elif isinstance(o, dict):
                for v in o.values():
                    r = rec(v)
                    if r is not None:
                        return r
            return None

        return rec(obj)


class CachedExporter:
    def __init__(self, collector: OnloadCollector, cache_seconds: int):
        self.collector = collector
        self.cache_seconds = max(0, int(cache_seconds))
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._cached_payload = ""
        self._cached_meta: Dict[str, Any] = {}

        self._scrapes_total = 0.0
        self._collect_errors_total = 0.0
        self._last_collect_success = 0.0
        self._last_collect_duration = 0.0

    def get_metrics_payload(self) -> str:
        with self._lock:
            self._scrapes_total += 1.0
            age = now_monotonic() - self._cached_at
            if self._cached_payload and self.cache_seconds > 0 and age <= self.cache_seconds:
                return self._cached_payload

        start = now_monotonic()
        reg, meta = self.collector.collect()
        dur = now_monotonic() - start

        self._last_collect_duration = dur
        success = 1.0 if (meta.get("method") not in (None, "failed")) else 0.0
        if meta.get("errors"):
            self._collect_errors_total += float(len(meta["errors"]))
        self._last_collect_success = success

        mf_info = reg.family(
            "onload_exporter_build_info",
            "gauge",
            "Build information about the exporter (value is always 1).",
        )
        mf_info.add({"name": EXPORTER_NAME, "version": EXPORTER_VERSION}, 1.0)

        mf = reg.family(
            "onload_exporter_scrapes_total",
            "counter",
            "Total number of HTTP scrapes served by this exporter process.",
        )
        mf.add({}, self._scrapes_total)

        mf = reg.family(
            "onload_exporter_collect_duration_seconds",
            "gauge",
            "Time spent collecting metrics on last collection.",
        )
        mf.add({}, self._last_collect_duration)

        mf = reg.family(
            "onload_exporter_collect_success",
            "gauge",
            "Whether the last collection succeeded (1) or not (0).",
        )
        mf.add({}, self._last_collect_success)

        mf = reg.family(
            "onload_exporter_collect_errors_total",
            "counter",
            "Total count of collection/parsing errors observed by this exporter.",
        )
        mf.add({}, self._collect_errors_total)

        mf = reg.family(
            "onload_exporter_collect_method",
            "gauge",
            "Collection method used for the last scrape (label=method, value=1).",
        )
        method = sanitize_label_value(
            str(meta.get("method", "unknown"))) or "unknown"
        mf.add({"method": method}, 1.0)

        payload = reg.render_openmetrics()

        with self._lock:
            self._cached_payload = payload
            self._cached_meta = meta
            self._cached_at = now_monotonic()

        return payload


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def make_handler(exporter: CachedExporter):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/metrics", "/"):
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"404 not found\n")
                return

            payload = exporter.get_metrics_payload().encode("utf-8")
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            if os.environ.get("ONLOAD_EXPORTER_HTTP_LOG") == "1":
                super().log_message(fmt, *args)

    return Handler


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Prometheus exporter for AMD/Xilinx Onload metrics (low-cardinality).")
    p.add_argument("--listen", default=DEFAULT_LISTEN,
                   help=f"Listen address (default: {DEFAULT_LISTEN})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help=f"Listen port (default: {DEFAULT_PORT})")
    p.add_argument("--cache-seconds", type=int, default=DEFAULT_CACHE_SECONDS,
                   help=f"Scrape cache seconds (default: {DEFAULT_CACHE_SECONDS})")
    p.add_argument("--cmd-timeout", type=int, default=DEFAULT_CMD_TIMEOUT,
                   help=f"Command timeout seconds (default: {DEFAULT_CMD_TIMEOUT})")
    p.add_argument("--prefer-orm", action="store_true",
                   help="Prefer orm_json if available (recommended).")
    p.add_argument("--no-orm", action="store_true",
                   help="Disable ORM and force stackdump parsing.")
    p.add_argument("--debug", action="store_true",
                   help="Debug mode (prints startup info to stderr).")
    return p.parse_args(argv)


def main(argv: List[str]) -> int:
    args = parse_args(argv)

    prefer_orm = args.prefer_orm and not args.no_orm

    collector = OnloadCollector(
        cmd_timeout_s=max(1, int(args.cmd_timeout)),
        prefer_orm=prefer_orm,
        debug=bool(args.debug),
    )
    exporter = CachedExporter(
        collector=collector, cache_seconds=max(0, int(args.cache_seconds)))

    server = ThreadingHTTPServer(
        (args.listen, int(args.port)), make_handler(exporter))

    sys.stderr.write(
        f"{EXPORTER_NAME} {EXPORTER_VERSION} listening on http://{args.listen}:{args.port}/metrics\n"
    )
    if args.debug:
        sys.stderr.write(
            f"  cache={args.cache_seconds}s timeout={args.cmd_timeout}s prefer_orm={prefer_orm}\n"
        )
    sys.stderr.flush()

    try:
        server.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
