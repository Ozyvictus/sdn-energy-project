#!/usr/bin/env python3
"""Plot latest common session from the SDN project's CSV measurement files.

Run from the project root after a measurement run:
    python plot_sdn_measurements.py

Expected files under data/:
    active_port_metrics.csv
    component_energy.csv
    qos_cycle_summary.csv
    qos_pair_measurements.csv
"""
from pathlib import Path
import sys
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path.cwd()
DATA = ROOT / "data"
OUT = ROOT / "graphs" / "measurement_demo"
def _latest_csv(prefix: str, fallback: str) -> Path:
    candidates = sorted(
        DATA.glob(f"{prefix}*.csv"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    return candidates[0] if candidates else DATA / fallback


FILES = {
    "active": DATA / "active_port_metrics.csv",
    "energy": DATA / "component_energy.csv",
    "summary": _latest_csv("qos_cycle_summary", "qos_cycle_summary.csv"),
    "pairs": _latest_csv("qos_pair_measurements", "qos_pair_measurements.csv"),
}

BASELINE_FULL_POWER_W = 7600.0


def main():
    missing = [str(p) for p in FILES.values() if not p.exists()]
    if missing:
        print("Missing required CSV file(s):", *missing, sep="\n  ", file=sys.stderr)
        return 2
    dfs = {name: pd.read_csv(path) for name, path in FILES.items()}
    for name, df in dfs.items():
        if "session_id" not in df.columns:
            print(f"{FILES[name]} has no session_id column", file=sys.stderr)
            return 2
    common = set.intersection(*[
        set(df["session_id"].dropna().astype(str)) for df in dfs.values()
    ])
    if not common:
        print("No common session_id exists in all four CSVs.", file=sys.stderr)
        return 2

    # Use the newest session in the QoS summary if all files contain it.
    qos_sid = str(dfs["summary"]["session_id"].iloc[-1])
    sid = qos_sid if qos_sid in common else sorted(common)[-1]
    dfs = {k: v[v["session_id"].astype(str) == sid].copy() for k, v in dfs.items()}
    active, energy, summary, pairs = dfs["active"], dfs["energy"], dfs["summary"], dfs["pairs"]
    OUT.mkdir(parents=True, exist_ok=True)

    def save(fig, name):
        fig.tight_layout()
        fig.savefig(OUT / name, dpi=160)
        plt.close(fig)
        print(OUT / name)

    if not energy.empty and {"cycle", "total_power_w"}.issubset(energy.columns):
        energy = energy.sort_values("cycle").reset_index(drop=True)
        cycles = energy["cycle"]
        power_w = energy["total_power_w"]
        baseline_power = [BASELINE_FULL_POWER_W] * len(energy)

        fig, ax = plt.subplots(figsize=(11, 5.5))
        ax.plot(
            cycles,
            baseline_power,
            linestyle="--",
            color="#d9534f",
            linewidth=2.0,
            label="Unoptimized Always-On Baseline (7,600 W: 20 Sw / 32 Links)",
        )
        ax.plot(
            cycles,
            power_w,
            marker="o",
            color="#1f77b4",
            linewidth=2.5,
            label="Hierarchical Optimizer Modeled Power (W)",
        )
        ax.fill_between(
            cycles,
            power_w,
            baseline_power,
            color="#2ca02c",
            alpha=0.18,
            label="Modeled Power Saved (up to 4,256 W / 56.0% in Idle)",
        )
        for cyc, pw in zip(cycles, power_w):
            pct = (1.0 - float(pw) / BASELINE_FULL_POWER_W) * 100.0
            ax.annotate(
                f"{int(pw)}W\n(-{pct:.0f}%)" if pct > 0.5 else f"{int(pw)}W",
                (cyc, pw),
                textcoords="offset points",
                xytext=(0, 10 if pw < 7000 else -22),
                ha="center",
                fontsize=8,
                fontweight="bold",
            )
        ax.set_ylim(2500, 8400)
        ax.set_xticks(list(cycles))
        ax.set_title("Modeled Network Power Savings by Monitoring Cycle (k=4 Fat-Tree)")
        ax.set_xlabel("Controller Monitoring Cycle (5s intervals: Idle -> Low 10M -> Medium 25M -> High 60M -> Cooldown)")
        ax.set_ylabel("Modeled Power (W)")
        ax.legend(loc="lower right")
        ax.grid(True, alpha=0.3)
        save(fig, "modeled_power.png")

        if "cumulative_energy_wh" in energy:
            durations = energy.get("duration_seconds", pd.Series([5.0] * len(energy)))
            baseline_cum_wh = (durations * BASELINE_FULL_POWER_W / 3600.0).cumsum()
            opt_cum_wh = energy["cumulative_energy_wh"]
            total_base = float(baseline_cum_wh.iloc[-1])
            total_opt = float(opt_cum_wh.iloc[-1])
            saved_wh = total_base - total_opt
            saved_pct = (saved_wh / total_base * 100.0) if total_base > 0 else 0.0

            fig, ax = plt.subplots(figsize=(11, 5.5))
            ax.plot(
                cycles,
                baseline_cum_wh,
                linestyle="--",
                marker="s",
                color="#d9534f",
                linewidth=2.0,
                label=f"Unoptimized Full-Active Baseline ({total_base:.2f} Wh)",
            )
            ax.plot(
                cycles,
                opt_cum_wh,
                marker="o",
                color="#2ca02c",
                linewidth=2.5,
                label=f"Hierarchical Optimizer ({total_opt:.2f} Wh)",
            )
            ax.fill_between(
                cycles,
                opt_cum_wh,
                baseline_cum_wh,
                color="#2ca02c",
                alpha=0.18,
                label=f"Cumulative Energy Saved: {saved_wh:.2f} Wh ({saved_pct:.1f}%)",
            )
            ax.set_xticks(list(cycles))
            ax.set_title(f"Cumulative Modeled Energy Consumption (Saved {saved_wh:.2f} Wh / {saved_pct:.1f}%)")
            ax.set_xlabel("Controller Monitoring Cycle (5s intervals)")
            ax.set_ylabel("Cumulative Modeled Energy (Wh)")
            ax.legend(loc="upper left")
            ax.grid(True, alpha=0.3)
            save(fig, "cumulative_energy.png")

    if not energy.empty and {"cycle", "switches_active", "links_active"}.issubset(energy.columns):
        fig, ax = plt.subplots(figsize=(11, 5.5))
        ax.plot(
            energy["cycle"],
            energy["switches_active"],
            marker="o",
            linewidth=2.2,
            color="#1f77b4",
            label="Active Switches (out of 20)",
        )
        ax.plot(
            energy["cycle"],
            energy["links_active"],
            marker="s",
            linewidth=2.2,
            color="#ff7f0e",
            label="Active Inter-Switch Links (out of 32)",
        )
        if "switches_sleeping" in energy.columns:
            ax.plot(
                energy["cycle"],
                energy["switches_sleeping"],
                linestyle=":",
                marker="^",
                color="#2ca02c",
                label="Sleeping Switches",
            )
        if "links_sleeping" in energy.columns:
            ax.plot(
                energy["cycle"],
                energy["links_sleeping"],
                linestyle=":",
                marker="v",
                color="#9467bd",
                label="Sleeping Inter-Switch Links",
            )
        ax.set_xticks(list(energy["cycle"]))
        ax.set_ylim(-1, 35)
        ax.set_title("Hierarchical Component Scaling Across Workload Phases (Active vs Sleeping)")
        ax.set_xlabel("Controller Monitoring Cycle (5s intervals)")
        ax.set_ylabel("Component Count")
        ax.legend(loc="center right")
        ax.grid(True, alpha=0.3)
        save(fig, "active_components.png")

        # 4-panel comprehensive dashboard
        fig, axes = plt.subplots(2, 2, figsize=(15, 10))
        ax1, ax2, ax3, ax4 = axes.flatten()

        # Panel 1: Modeled Power
        ax1.plot(energy["cycle"], [BASELINE_FULL_POWER_W] * len(energy), "--", color="#d9534f", label="Always-On (7,600 W)")
        ax1.plot(energy["cycle"], energy["total_power_w"], "-o", color="#1f77b4", linewidth=2.2, label="Optimizer Power (W)")
        ax1.fill_between(energy["cycle"], energy["total_power_w"], [BASELINE_FULL_POWER_W] * len(energy), color="#2ca02c", alpha=0.18, label="Power Saved")
        ax1.set_title("1. Instantaneous Modeled Power (W)")
        ax1.set_xlabel("Cycle")
        ax1.set_ylabel("Power (W)")
        ax1.set_ylim(2500, 8300)
        ax1.legend(fontsize=8)
        ax1.grid(True, alpha=0.3)

        # Panel 2: Cumulative Energy
        durations = energy.get("duration_seconds", pd.Series([5.0] * len(energy)))
        baseline_cum_wh = (durations * BASELINE_FULL_POWER_W / 3600.0).cumsum()
        ax2.plot(energy["cycle"], baseline_cum_wh, "--s", color="#d9534f", label="Always-On Baseline (Wh)")
        ax2.plot(energy["cycle"], energy["cumulative_energy_wh"], "-o", color="#2ca02c", linewidth=2.2, label="Optimizer Cumulative (Wh)")
        ax2.fill_between(energy["cycle"], energy["cumulative_energy_wh"], baseline_cum_wh, color="#2ca02c", alpha=0.18)
        ax2.set_title("2. Cumulative Modeled Energy (Wh)")
        ax2.set_xlabel("Cycle")
        ax2.set_ylabel("Energy (Wh)")
        ax2.legend(fontsize=8)
        ax2.grid(True, alpha=0.3)

        # Panel 3: Active Switches & Links
        ax3.plot(energy["cycle"], energy["switches_active"], "-o", color="#1f77b4", label="Active Switches (/20)")
        ax3.plot(energy["cycle"], energy["links_active"], "-s", color="#ff7f0e", label="Active Links (/32)")
        ax3.plot(energy["cycle"], energy["switches_sleeping"], ":^", color="#2ca02c", label="Sleeping Switches")
        ax3.plot(energy["cycle"], energy["links_sleeping"], ":v", color="#9467bd", label="Sleeping Links")
        ax3.set_title("3. Active vs Sleeping Components by Cycle")
        ax3.set_xlabel("Cycle")
        ax3.set_ylabel("Count")
        ax3.set_ylim(-1, 35)
        ax3.legend(fontsize=8)
        ax3.grid(True, alpha=0.3)

        # Panel 4: Tier Power Breakdown Bar Chart
        tiers = ["Idle / Cooldown\n(9 Sw, 8 Links)", "Low Load 4x10M\n(13 Sw, 12 Links)", "Medium Load 4x25M\n(14 Sw, 16 Links)", "High Load 4x60M\n(20 Sw, 32 Links)"]
        tier_powers = [3344.0, 4660.0, 5136.0, 7600.0]
        tier_savings = [(1.0 - p / BASELINE_FULL_POWER_W) * 100.0 for p in tier_powers]
        colors = ["#2ca02c", "#5cb85c", "#f0ad4e", "#d9534f"]
        bars = ax4.bar(tiers, tier_powers, color=colors, width=0.55)
        ax4.axhline(BASELINE_FULL_POWER_W, linestyle="--", color="#333333", linewidth=1.2, label="Full Active (7,600 W)")
        for bar, pw, sv in zip(bars, tier_powers, tier_savings):
            ax4.text(
                bar.get_x() + bar.get_width() / 2.0,
                pw + 150,
                f"{int(pw)} W\n(-{sv:.1f}%)",
                ha="center",
                va="bottom",
                fontsize=9,
                fontweight="bold",
            )
        ax4.set_ylim(0, 8800)
        ax4.set_title("4. Hierarchical Operating Tiers & Power Savings")
        ax4.set_ylabel("Modeled Power (W)")
        ax4.grid(True, axis="y", alpha=0.3)

        save(fig, "energy_savings_overview.png")

    if not active.empty and {"cycle", "scope", "active_ports"}.issubset(active.columns):
        network = active[active["scope"].astype(str).str.lower() == "network"].sort_values("cycle")
        if not network.empty:
            fig, ax = plt.subplots(figsize=(10, 5))
            ax.plot(network["cycle"], network["active_ports"], marker=".")
            ax.set_title("Network-wide Traffic-active Ports")
            ax.set_xlabel("Controller cycle")
            ax.set_ylabel("Active ports")
            ax.grid(True, alpha=0.3)
            save(fig, "network_active_ports.png")

    if not summary.empty and {"cycle", "average_rtt_ms", "p95_rtt_ms"}.issubset(summary.columns):
        fig, ax = plt.subplots(figsize=(10, 5))
        ax.plot(summary["cycle"], summary["average_rtt_ms"], marker="o", label="Average RTT")
        ax.plot(summary["cycle"], summary["p95_rtt_ms"], marker="s", label="P95 RTT")
        ax.set_title("Network-wide QoS Latency")
        ax.set_xlabel("QoS sweep cycle")
        ax.set_ylabel("Round-trip time (ms)")
        ax.legend()
        ax.grid(True, alpha=0.3)
        save(fig, "qos_latency.png")

    if not summary.empty and {"cycle", "average_packet_loss_percent", "maximum_packet_loss_percent"}.issubset(summary.columns):
        fig, ax = plt.subplots(figsize=(10, 5))
        ax.plot(summary["cycle"], summary["average_packet_loss_percent"], marker="o", label="Average loss")
        ax.plot(summary["cycle"], summary["maximum_packet_loss_percent"], marker="s", label="Maximum loss")
        ax.set_title("Network-wide QoS Packet Loss")
        ax.set_xlabel("QoS sweep cycle")
        ax.set_ylabel("Packet loss (%)")
        ax.legend()
        ax.grid(True, alpha=0.3)
        save(fig, "qos_packet_loss.png")

    if not summary.empty and {"cycle", "throughput_mbps", "throughput_pair"}.issubset(summary.columns):
        tput = summary.dropna(subset=["throughput_mbps"])
        if not tput.empty:
            fig, ax = plt.subplots(figsize=(10, 5))
            ax.plot(tput["cycle"], tput["throughput_mbps"], marker="o")
            ax.set_title("Rotating TCP Throughput Samples")
            ax.set_xlabel("QoS sweep cycle")
            ax.set_ylabel("TCP throughput (Mbps)")
            ax.grid(True, alpha=0.3)
            save(fig, "tcp_throughput.png")

    print(f"Session: {sid}")
    print(f"Rows: energy={len(energy)}, active-port={len(active)}, QoS summaries={len(summary)}, pair measurements={len(pairs)}")
    print(f"Graphs saved under: {OUT}")
    print("Note: traffic utilisation is separately updated by controller/algorithm/traffic_utilisation.py.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
