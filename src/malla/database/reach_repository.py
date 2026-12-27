"""Node reach analytics: how far a node's packets actually get.

Every ``packet_history`` row is one gateway observation of one mesh packet.
Grouping the observations of a node's packets by ``mesh_packet_id`` and
counting distinct ``gateway_id`` values yields, per transmitted packet, how
many gateways heard it — the node's real reach. Aggregated over a window this
answers the operator questions the packet list cannot:

- how many gateways typically hear me (median, quartiles),
- what fraction of my packets reach a robust audience,
- is my reach improving or degrading over time,
- which gateways hear me consistently, at what hop depth and signal quality.

Reach thresholds are *derived from the node itself*: the report reports the
share of packets heard by at least the node's lower-quartile audience, its
median audience, and its upper-quartile audience, so a weak node and a very
well-heard node both get a meaningful "robust / typical / wide" reading
instead of a fixed cutoff that only fits the middle of the pack.
"""

from __future__ import annotations

import logging
import statistics
import time
from collections import defaultdict
from typing import Any

from ..utils.geo_utils import calculate_distance
from . import dialect
from .connection import get_db_connection, pinned_index_available

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 90

# Fallback audience thresholds used only when the node's own distribution is
# too small to derive quartiles meaningfully.
FALLBACK_ROBUST = 3
FALLBACK_WIDE = 10
MIN_PACKETS_FOR_QUARTILES = 8

# Packets that represent genuine node transmissions worth counting for
# reach. Everything not listed here is mesh-protocol chatter (routing,
# traceroute probes, serial, store-and-forward, admin) that an operator does
# not think of as "their traffic" — while UNKNOWN_APP is real (usually
# encrypted channel) traffic and must count.
REACHABLE_PORTNUMS = (
    0,  # UNKNOWN_APP — encrypted channel traffic
    1,  # TEXT_MESSAGE_APP
    3,  # POSITION_APP
    4,  # NODEINFO_APP
    67,  # TELEMETRY_APP
    71,  # NEIGHBORINFO_APP
)

MAX_HOP_DEPTH = 7
MAX_GATEWAY_ROWS = 60
# Relay-chain resolution caps: at most this many (gateway, relay byte) pairs
# are resolved per request, and at most this many candidate relays are kept
# per pair. Keeps the busy-gateway scans bounded.
MAX_RELAY_PAIRS = 180
MAX_RELAY_CANDIDATES = 3
# A relay candidate with a known position must sit within this range of the
# gateway it feeds; anything farther is a last-byte coincidence.
MAX_RELAY_DISTANCE_KM = 60


def _pinned_index_hint(name: str) -> str:
    """``INDEXED BY <name>``, or empty while the index is still being built.

    The capture daemon's BLOCKING migration builds ``packet_history`` indexes
    over millions of rows; a hard pin would raise ``no such index`` for that
    whole window. Same degradation contract as the node-detail queries.
    """
    return dialect.indexed_by(name, available=pinned_index_available(name))


def _retention_cap_days() -> int:
    """Data-retention window in days, when a finite retention is configured.

    Reaching further back than what the capture daemon still keeps would
    silently truncate the report; capping keeps every choice honest.
    """
    try:
        from ..config import get_config

        hours = get_config().data_retention_hours or 0
        # Retention is configured in hours, so round UP to whole days: a
        # 360h (15d) retention must not degrade to a 1-day report window.
        return max(1, (hours + 23) // 24) if hours else 0
    except Exception:  # noqa: BLE001 - config must never break the report
        return 0


def get_node_header(node_id: int) -> dict[str, Any] | None:
    """Lightweight node existence and display-name lookup for the reach page.

    Avoids the full all-time packet/neighbor/gateway queries of
    ``NodeRepository.get_node_details`` when only ``node_id`` and ``node_name``
    are needed for the header and breadcrumb.
    """
    if node_id <= 0:
        return None
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT node_id, long_name, short_name FROM node_info WHERE node_id = ?",
            (node_id,),
        ).fetchone()
        if row:
            name = row["long_name"] or row["short_name"] or f"!{node_id:08x}"
            return {"node_id": row["node_id"], "node_name": name}
        seen = cur.execute(
            "SELECT 1 FROM packet_history WHERE from_node_id = ? LIMIT 1",
            (node_id,),
        ).fetchone()
        if seen:
            return {"node_id": node_id, "node_name": f"!{node_id:08x}"}
        return None
    finally:
        conn.close()


def get_node_reach(node_id: int, days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
    """Compute the complete reach report for one node.

    Returns an empty-shaped report when the node transmitted nothing in the
    window; callers decide how to present that.
    """
    days = max(1, min(days, MAX_WINDOW_DAYS))
    retention_days = _retention_cap_days()
    if retention_days:
        days = min(days, retention_days)
    since = time.time() - days * 86400
    placeholders = ", ".join(str(p) for p in REACHABLE_PORTNUMS)
    day_floor = int(since) // 86400 * 86400

    # Filter directly on from_node_id + timestamp + non-zero mesh_packet_id so
    # SQLite uses the sender/time index and never correlates mesh_packet_id=0
    # or collisions from other nodes / outside the window.
    packet_where = (
        f"p.from_node_id = :node AND p.timestamp >= :since "
        f"AND p.mesh_packet_id IS NOT NULL AND p.mesh_packet_id != 0 "
        f"AND p.portnum IN ({placeholders})"
    )

    conn = get_db_connection()
    try:
        cur = conn.cursor()

        # Per-packet gateway counts, bucketed by the UTC day the packet was
        # first heard so a packet straddling midnight is counted once.
        rows = cur.execute(
            f"""
            SELECT {dialect.trunc_int("(MIN(p.timestamp) - :day_floor) / 86400")} AS day,
                   COUNT(DISTINCT p.gateway_id) AS n_rx
            FROM packet_history p
            WHERE {packet_where}
              AND p.gateway_id IS NOT NULL
            GROUP BY p.mesh_packet_id
            """,
            {"node": node_id, "since": since, "day_floor": day_floor},
        ).fetchall()

        by_day: dict[int, list[int]] = defaultdict(list)
        packet_reaches: list[int] = []
        for day, n_rx in rows:
            by_day[day].append(n_rx)
            packet_reaches.append(n_rx)

        total_packets = len(packet_reaches)
        if not total_packets:
            return _empty_report(days)

        # Dynamic audience thresholds derived from the node's own reach
        # distribution: quartiles. A node heard by 40 gateways gets its
        # "robust" line at its own p25, not at a fixed 3.
        if total_packets >= MIN_PACKETS_FOR_QUARTILES:
            q1, med, q3 = (
                statistics.quantiles(packet_reaches, n=4, method="inclusive")[0],
                statistics.median(packet_reaches),
                statistics.quantiles(packet_reaches, n=4, method="inclusive")[2],
            )
            robust_threshold = max(1, round(q1))
            typical = round(med)
            wide_threshold = max(robust_threshold + 1, round(q3))
        else:
            robust_threshold, typical, wide_threshold = (
                FALLBACK_ROBUST,
                round(statistics.median(packet_reaches)),
                FALLBACK_WIDE,
            )

        def _pct_at(threshold: int) -> int:
            return round(
                100 * sum(1 for n in packet_reaches if n >= threshold) / total_packets
            )

        timeline = [
            {
                "day": day,
                "packets": len(by_day[day]),
                "median_reach": statistics.median(by_day[day]),
                "robust_pct": round(
                    100
                    * sum(1 for n in by_day[day] if n >= robust_threshold)
                    / len(by_day[day])
                ),
                "wide_pct": round(
                    100
                    * sum(1 for n in by_day[day] if n >= wide_threshold)
                    / len(by_day[day])
                ),
            }
            for day in sorted(by_day)
        ]

        # Reach distribution histogram: how many packets were heard by
        # exactly 1, 2, 3... gateways, across the full observed range.
        reach_counts: dict[int, int] = defaultdict(int)
        for n in packet_reaches:
            reach_counts[n] += 1
        # Gateway breakdown: who hears this node, at what hop depth, with
        # what signal quality and how recently. Resolved to node names.
        gateway_rows = cur.execute(
            f"""
            SELECT p.gateway_id,
                   COUNT(DISTINCT p.mesh_packet_id) AS heard,
                   AVG(p.hop_start - p.hop_limit) AS avg_hops,
                   MAX(p.timestamp) AS last_heard,
                   AVG(p.snr) AS avg_snr,
                   AVG(CASE WHEN p.rssi BETWEEN -160 AND 0 THEN p.rssi END) AS avg_rssi
            FROM packet_history p
            WHERE {packet_where}
              AND p.gateway_id IS NOT NULL
            GROUP BY p.gateway_id
            ORDER BY heard DESC
            LIMIT {MAX_GATEWAY_ROWS}
            """,
            {"node": node_id, "since": since},
        ).fetchall()

        # Relay candidates per gateway: the relay_node byte this node's packets
        # carried when that gateway heard them, resolved to nodes the gateway
        # received directly whose id ends in that byte. This exposes the likely
        # last-hop relays so operators can build relay chains.
        #
        # Pairs are capped to the most-observed ones: resolving a pair means
        # scanning that gateway's direct receptions, which for busy gateways is
        # the single most expensive step of this page.
        relay_pair_rows = cur.execute(
            f"""
            SELECT p.gateway_id, p.relay_node & 0xFF AS relay_byte,
                   COUNT(DISTINCT p.mesh_packet_id) AS obs
            FROM packet_history p
            WHERE {packet_where}
              AND p.relay_node IS NOT NULL AND p.relay_node != 0
              AND p.gateway_id IS NOT NULL
            GROUP BY p.gateway_id, relay_byte
            ORDER BY obs DESC
            LIMIT {MAX_RELAY_PAIRS}
            """,
            {"node": node_id, "since": since},
        ).fetchall()

        relay_by_gateway: dict[str, list[dict[str, Any]]] = {}
        if relay_pair_rows:
            bytes_by_gateway: dict[str, set[int]] = defaultdict(set)
            node_obs_by_pair: dict[tuple[str, int], int] = {}
            for gid, relay_byte, obs in relay_pair_rows:
                bytes_by_gateway[gid].add(int(relay_byte))
                node_obs_by_pair[(gid, int(relay_byte))] = obs
            for gid, wanted_bytes in bytes_by_gateway.items():
                byte_list = sorted(wanted_bytes)
                byte_placeholders = ",".join("?" for _ in byte_list)
                # Exclude the originating node and the gateway itself: neither
                # is an external relay feeding the gateway.
                excluded_ids = {node_id}
                try:
                    excluded_ids.add(int(str(gid).lstrip("!"), 16))
                except ValueError:
                    pass
                excl_placeholders = ",".join("?" for _ in excluded_ids)
                # Scope: relay_pair_rows comes solely from THIS node's packets
                # (from_node_id = :node), so every candidate pair is a relay
                # byte this node's transmissions actually carried at that
                # gateway. Candidates are then the nodes the gateway receives
                # directly (0 hops travelled) whose id last byte matches.
                # mesh_packet_id cannot tie the re-broadcast to the relay: a
                # relay forwards the original packet keeping the original
                # sender, so no packet_history row carries the relay's own id.
                # Two anchors keep the candidate set honest: the shared last
                # byte here, and a tight distance band between candidate and
                # gateway (applied below, once positions are known).
                direct_rows = cur.execute(
                    f"""
                    SELECT from_node_id, from_node_id & 0xFF AS byte,
                           COUNT(DISTINCT mesh_packet_id) AS direct_obs
                    FROM packet_history
                    {_pinned_index_hint("idx_packet_history_direct_gateway_lastbyte")}
                    WHERE gateway_id = ?
                      AND (from_node_id & 0xFF) IN ({byte_placeholders})
                      AND hop_start = hop_limit
                      AND from_node_id IS NOT NULL
                      AND from_node_id NOT IN ({excl_placeholders})
                    GROUP BY from_node_id
                    ORDER BY direct_obs DESC
                    LIMIT {MAX_RELAY_CANDIDATES * 4}
                    """,
                    [gid, *byte_list, *sorted(excluded_ids)],
                ).fetchall()
                for row in direct_rows:
                    if row["byte"] not in wanted_bytes:
                        continue
                    entry = relay_by_gateway.setdefault(gid, [])
                    entry.append(
                        {
                            "node_id": row["from_node_id"],
                            "hex_id": f"!{row['from_node_id']:08x}",
                            "last_byte": f"{row['byte']:02x}",
                            # obs counts THIS node's packets that arrived at
                            # the gateway carrying this relay byte - the
                            # relay's observed contribution, not the
                            # candidate's own traffic.
                            "obs": node_obs_by_pair[(gid, row["byte"])],
                        }
                    )

        for cands in relay_by_gateway.values():
            cands.sort(key=lambda c: -c["obs"])

        # Names and positions for every relay candidate, so the table can link
        # them and the map can draw the gateway -> likely-relay edges.
        cand_ids = list(
            {c["node_id"] for cands in relay_by_gateway.values() for c in cands}
        )
        cand_names: dict[int, tuple[str | None, str | None]] = {}
        if cand_ids:
            id_placeholders = ",".join("?" for _ in cand_ids)
            name_rows = cur.execute(
                f"""
                SELECT node_id, long_name, short_name
                FROM node_info WHERE node_id IN ({id_placeholders})
                """,
                cand_ids,
            ).fetchall()
            cand_names = {
                r["node_id"]: (r["long_name"], r["short_name"]) for r in name_rows
            }
        cand_positions = _resolve_node_id_positions(cur, cand_ids) if cand_ids else {}
        for cands in relay_by_gateway.values():
            for c in cands:
                long_name, short_name = cand_names.get(c["node_id"], (None, None))
                c["node_name"] = long_name or c["hex_id"]
                c["short_name"] = short_name or c["hex_id"][-4:]
                pos = cand_positions.get(c["node_id"])
                c["lat"], c["lon"] = pos if pos else (None, None)

        # Distance sanity: a relay only makes sense within radio range of the
        # gateway it feeds. Drop candidates whose known position puts them
        # beyond MAX_RELAY_DISTANCE_KM of that gateway *before* truncating to
        # MAX_RELAY_CANDIDATES so distant last-byte coincidences never crowd
        # out genuine nearby relays.
        if relay_by_gateway:
            gw_pos_lookup = _resolve_gateway_positions(
                cur, list(relay_by_gateway.keys())
            )
            for gid in list(relay_by_gateway.keys()):
                gw_pos = gw_pos_lookup.get(gid)
                if not gw_pos:
                    del relay_by_gateway[gid][MAX_RELAY_CANDIDATES:]
                    continue
                kept = []
                for c in relay_by_gateway[gid]:
                    if c["lat"] is None:
                        kept.append(c)
                        continue
                    if (
                        calculate_distance(gw_pos[0], gw_pos[1], c["lat"], c["lon"])
                        <= MAX_RELAY_DISTANCE_KM
                    ):
                        kept.append(c)
                if kept:
                    relay_by_gateway[gid] = kept[:MAX_RELAY_CANDIDATES]
                else:
                    del relay_by_gateway[gid]

        gateway_ids = [gid for gid, *_ in gateway_rows]
        names = _resolve_gateway_names(cur, gateway_ids)
        # The stat tile must not inherit MAX_GATEWAY_ROWS: count every distinct
        # gateway that heard the node, not just the rows rendered in the table.
        unique_gateways = cur.execute(
            f"""
            SELECT COUNT(DISTINCT p.gateway_id)
            FROM packet_history p
            WHERE {packet_where}
              AND p.gateway_id IS NOT NULL
            """,
            {"node": node_id, "since": since},
        ).fetchone()[0]

        node_pos = _resolve_node_position(cur, node_id)
        gw_positions = _resolve_gateway_positions(cur, gateway_ids)

        gateways = []
        for gid, heard, avg_hops, last_heard, avg_snr, avg_rssi in gateway_rows:
            gw_pos = gw_positions.get(gid)
            distance_km = None
            if node_pos and gw_pos:
                distance_km = round(
                    calculate_distance(node_pos[0], node_pos[1], gw_pos[0], gw_pos[1]),
                    1,
                )
            gateways.append(
                {
                    "gateway_id": gid,
                    "name": names.get(gid, (gid, gid))[0],
                    "short_name": names.get(gid, ("", gid[-4:]))[1],
                    "heard": heard,
                    "pct": round(100 * heard / total_packets, 1),
                    "avg_hops": round(avg_hops, 2) if avg_hops is not None else None,
                    "avg_snr": round(avg_snr, 1) if avg_snr is not None else None,
                    "avg_rssi": round(avg_rssi) if avg_rssi is not None else None,
                    "last_heard": last_heard,
                    "last_heard_label": _relative_time(last_heard),
                    "lat": gw_pos[0] if gw_pos else None,
                    "lon": gw_pos[1] if gw_pos else None,
                    "distance_km": distance_km,
                    "relay_candidates": relay_by_gateway.get(gid, []),
                }
            )

        # Gateway coverage curve: how many of the node's packet-receptions
        # the top-N gateways explain. Tells an operator whether their reach
        # is broad (many similar gateways) or concentrated (one big gateway).
        heard_sorted = sorted((g["heard"] for g in gateways), reverse=True)
        total_heard = sum(heard_sorted) or 1
        cumulative = 0
        coverage = []
        for i, h in enumerate(heard_sorted[:15], start=1):
            cumulative += h
            coverage.append(
                {"gateways": i, "pct": round(100 * cumulative / total_heard)}
            )

        # Hop-depth distribution of the node's reception observations: how
        # deep into the mesh the packets physically travelled.
        hop_rows = cur.execute(
            f"""
            SELECT (p.hop_start - p.hop_limit) AS hops,
                   COUNT(DISTINCT {dialect.concat("p.mesh_packet_id", "'/'", "p.gateway_id")}) AS obs,
                   AVG(p.snr) AS avg_snr
            FROM packet_history p
            WHERE {packet_where}
              AND p.gateway_id IS NOT NULL
              AND p.hop_start IS NOT NULL AND p.hop_limit IS NOT NULL
              AND (p.hop_start - p.hop_limit) BETWEEN 0 AND {MAX_HOP_DEPTH}
            GROUP BY hops ORDER BY hops
            """,
            {"node": node_id, "since": since},
        ).fetchall()

        total_obs = sum(o for _, o, _ in hop_rows) or 1
        hops = [
            {
                "hops": h,
                "obs": o,
                "pct": round(100 * o / total_obs, 1),
                "avg_snr": round(avg_snr, 1) if avg_snr is not None else None,
            }
            for h, o, avg_snr in hop_rows
        ]

        # Hour-of-day pattern (UTC): when does this node get heard well?
        # Returns BOTH the per-day scatter (every day's per-hour audience, so
        # variance across days stays visible) and the overall average.
        hour_rows = cur.execute(
            f"""
            SELECT {dialect.trunc_int("(MIN(p.timestamp) - :day_floor) / 86400")} AS day,
                   {dialect.trunc_int(dialect.unix_hour("MIN(p.timestamp)"))} AS hour,
                   COUNT(DISTINCT p.gateway_id) AS n_rx
            FROM packet_history p
            WHERE {packet_where}
              AND p.gateway_id IS NOT NULL
            GROUP BY p.mesh_packet_id
            """,
            {"node": node_id, "since": since, "day_floor": day_floor},
        ).fetchall()
        by_hour: dict[int, list[float]] = defaultdict(list)
        hourly_points = [
            {"day": day, "hour": hour, "reach": n_rx} for day, hour, n_rx in hour_rows
        ]
        for _day, hour, n_rx in hour_rows:
            by_hour[hour].append(n_rx)
        hourly = [
            {
                "hour": h,
                "packets": len(by_hour[h]),
                "avg_reach": round(statistics.mean(by_hour[h]), 1),
                "median_reach": statistics.median(by_hour[h]),
            }
            for h in sorted(by_hour)
        ]

        # Best and worst day in the window, for a headline glance.
        best_day = max(timeline, key=lambda t: t["median_reach"])
        worst_day = min(timeline, key=lambda t: t["median_reach"])

        return {
            "window_days": days,
            "day_floor": day_floor,
            "retention_days": retention_days or None,
            "total_packets": total_packets,
            "unique_gateways": unique_gateways,
            "median_reach": typical,
            "q1_reach": robust_threshold,
            "q3_reach": wide_threshold,
            "robust_threshold": robust_threshold,
            "wide_threshold": wide_threshold,
            "robust_pct": _pct_at(robust_threshold),
            "typical_pct": _pct_at(typical),
            "wide_pct": _pct_at(wide_threshold),
            "timeline": timeline,
            "reach_histogram": [
                {"gateways": n, "packets": c} for n, c in sorted(reach_counts.items())
            ],
            "gateways": gateways,
            "node_position": node_pos,
            "gateway_coverage": coverage,
            "hops": hops,
            "hourly": hourly,
            "hourly_points": hourly_points,
            "best_day": best_day,
            "worst_day": worst_day,
        }
    finally:
        conn.close()


def _relative_time(epoch: float | None) -> str:
    """Compact relative label for a unix timestamp ('3m ago', '2h ago')."""
    if not epoch:
        return "never"
    delta = time.time() - epoch
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _resolve_gateway_names(cur, gateway_ids: list[str]) -> dict[str, tuple[str, str]]:
    """Resolve '!hex' gateway ids to (long_name, short_name) via node_info."""
    ints: list[int] = []
    for gid in gateway_ids:
        try:
            ints.append(int(str(gid).lstrip("!"), 16))
        except ValueError:
            continue
    if not ints:
        return {}
    placeholders = ",".join("?" for _ in ints)
    rows = cur.execute(
        f"""
        SELECT {dialect.node_hex("node_id")} AS gid,
               MAX(long_name) AS long_name,
               MAX(short_name) AS short_name
        FROM node_info
        WHERE node_id IN ({placeholders})
        GROUP BY node_id
        """,
        ints,
    ).fetchall()
    return {
        r["gid"]: (r["long_name"] or r["gid"], r["short_name"] or r["gid"][-4:])
        for r in rows
    }


def _resolve_node_position(cur, node_id: int) -> tuple[float, float] | None:
    """Latest known (lat, lon) of the node, from the positions rollup."""
    row = cur.execute(
        "SELECT latitude, longitude FROM node_latest_position "
        "WHERE node_id = ? AND latitude IS NOT NULL AND longitude IS NOT NULL",
        (node_id,),
    ).fetchone()
    if (
        not row
        or row["latitude"] is None
        or row["longitude"] is None
        or (row["latitude"] == 0 and row["longitude"] == 0)
    ):
        return None
    return row["latitude"], row["longitude"]


def _resolve_gateway_positions(
    cur, gateway_ids: list[str]
) -> dict[str, tuple[float, float]]:
    """Latest known (lat, lon) per '!hex' gateway id."""
    ints: list[int] = []
    for gid in gateway_ids:
        try:
            ints.append(int(str(gid).lstrip("!"), 16))
        except ValueError:
            continue
    if not ints:
        return {}
    placeholders = ",".join("?" for _ in ints)
    rows = cur.execute(
        f"""
        SELECT {dialect.node_hex("node_id")} AS gid, latitude, longitude
        FROM node_latest_position
        WHERE node_id IN ({placeholders})
          AND latitude IS NOT NULL AND longitude IS NOT NULL
          AND NOT (latitude = 0 AND longitude = 0)
        """,
        ints,
    ).fetchall()
    return {r["gid"]: (r["latitude"], r["longitude"]) for r in rows}


def _resolve_node_id_positions(
    cur, node_ids: list[int]
) -> dict[int, tuple[float, float]]:
    """Latest known (lat, lon) per decimal node id."""
    if not node_ids:
        return {}
    placeholders = ",".join("?" for _ in node_ids)
    rows = cur.execute(
        f"""
        SELECT node_id, latitude, longitude
        FROM node_latest_position
        WHERE node_id IN ({placeholders})
          AND latitude IS NOT NULL AND longitude IS NOT NULL
          AND NOT (latitude = 0 AND longitude = 0)
        """,
        node_ids,
    ).fetchall()
    return {r["node_id"]: (r["latitude"], r["longitude"]) for r in rows}


def _empty_report(days: int) -> dict[str, Any]:
    return {
        "window_days": days,
        "day_floor": int(time.time() - days * 86400) // 86400 * 86400,
        "retention_days": _retention_cap_days() or None,
        "total_packets": 0,
        "unique_gateways": 0,
        "median_reach": 0,
        "q1_reach": 0,
        "q3_reach": 0,
        "robust_threshold": FALLBACK_ROBUST,
        "wide_threshold": FALLBACK_WIDE,
        "robust_pct": 0,
        "typical_pct": 0,
        "wide_pct": 0,
        "timeline": [],
        "reach_histogram": [],
        "gateways": [],
        "node_position": None,
        "gateway_coverage": [],
        "hops": [],
        "hourly": [],
        "hourly_points": [],
        "best_day": None,
        "worst_day": None,
    }
