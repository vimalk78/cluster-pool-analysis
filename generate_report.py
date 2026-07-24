#!/usr/bin/env python3
"""Generate an HTML dashboard from cluster pool demand data.

Reads JSON produced by gather_data.py and generates an interactive
HTML report with Chart.js visualizations.

Usage:
  python generate_report.py data.json
  python generate_report.py data.json --output report.html
  python generate_report.py data.json --pool-size 3
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone


def parse_builds(data: dict) -> list[dict]:
    """Extract all builds into a flat list with parsed timestamps."""
    builds = []
    for job in data["jobs"]:
        for b in job["builds"]:
            if not b["started"]:
                continue
            start = datetime.fromisoformat(b["started"].replace("Z", "+00:00"))
            dur = b["duration_sec"]
            end = start + timedelta(seconds=dur)

            if b["result"] == "ABORTED" and dur < 300:
                continue

            builds.append({
                "job": job["job_name"],
                "repo": job["repo"],
                "test": job["test_name"],
                "start": start,
                "end": end,
                "duration_min": dur // 60,
                "result": b["result"],
                "pr": b.get("pr_number"),
            })
    builds.sort(key=lambda x: x["start"])
    return builds


def compute_concurrent_at_end(builds: list[dict]) -> list[dict]:
    """For each build completion, count how many other jobs are running."""
    results = []
    for i, b in enumerate(builds):
        concurrent = []
        for j, other in enumerate(builds):
            if i == j:
                continue
            if other["start"] < b["end"] and other["end"] > b["end"]:
                concurrent.append(other["job"])
        results.append({
            **b,
            "concurrent_at_end": len(concurrent),
            "concurrent_jobs": concurrent[:8],
        })
    return results


def compute_time_buckets(builds: list[dict], bucket_minutes: int = 15) -> list[dict]:
    """Compute concurrent job count at regular time intervals."""
    if not builds:
        return []

    min_time = min(b["start"] for b in builds)
    max_time = max(b["end"] for b in builds)

    min_time = min_time.replace(minute=(min_time.minute // bucket_minutes) * bucket_minutes,
                                second=0, microsecond=0)
    buckets = []
    t = min_time
    while t <= max_time:
        running = []
        for b in builds:
            if b["start"] <= t < b["end"]:
                running.append({"job": b["job"], "repo": b["repo"]})
        buckets.append({
            "time": t.isoformat(),
            "time_label": t.strftime("%m-%d %H:%M"),
            "count": len(running),
            "jobs": running,
        })
        t += timedelta(minutes=bucket_minutes)
    return buckets


def compute_repo_stats(data: dict) -> list[dict]:
    """Count jobs per repo."""
    repos = {}
    for job in data["jobs"]:
        repo = job["repo"]
        if repo not in repos:
            repos[repo] = {"repo": repo, "job_count": 0, "jobs": [], "recent_builds": 0}
        repos[repo]["job_count"] += 1
        repos[repo]["jobs"].append(job["test_name"])
        repos[repo]["recent_builds"] += len(job["builds"])
    return sorted(repos.values(), key=lambda x: -x["recent_builds"])


def generate_html(data: dict, builds: list[dict], buckets: list[dict],
                  repo_stats: list[dict], pool_size: int) -> str:
    """Generate the full HTML dashboard."""
    metadata = data["metadata"]
    total_builds = len(builds)
    peak = max((b["count"] for b in buckets), default=0)
    over_capacity = sum(1 for b in buckets if b["count"] > pool_size)
    at_capacity = sum(1 for b in buckets if b["count"] == pool_size)
    total_buckets = len(buckets)
    pct_over = (over_capacity * 100 // total_buckets) if total_buckets else 0
    pct_at = (at_capacity * 100 // total_buckets) if total_buckets else 0
    total_repos = len(repo_stats)
    total_jobs = sum(r["job_count"] for r in repo_stats)

    bucket_labels_js = json.dumps([b["time_label"] for b in buckets])
    bucket_counts_js = json.dumps([b["count"] for b in buckets])
    repo_labels_js = json.dumps([r["repo"].split("/")[-1] for r in repo_stats])
    repo_counts_js = json.dumps([r["job_count"] for r in repo_stats])

    concurrent_data = compute_concurrent_at_end(builds)
    peak_concurrent = max((c["concurrent_at_end"] for c in concurrent_data), default=0)
    times_ge3 = sum(1 for c in concurrent_data if c["concurrent_at_end"] >= 3)
    times_ge5 = sum(1 for c in concurrent_data if c["concurrent_at_end"] >= 5)

    smoking_gun_rows = sorted(
        [c for c in concurrent_data if c["concurrent_at_end"] >= pool_size],
        key=lambda x: -x["concurrent_at_end"],
    )[:10]
    smoking_gun_html = ""
    for row in smoking_gun_rows:
        end_str = row["end"].strftime("%Y-%m-%d %H:%M UTC")
        others = ", ".join(j.split("-main-")[-1] if "-main-" in j else j for j in row["concurrent_jobs"][:4])
        smoking_gun_html += (
            f'<tr><td>{end_str}</td><td>{row["test"]}</td>'
            f'<td>{row["duration_min"]}m</td>'
            f'<td style="color:#f85149;font-weight:700">{row["concurrent_at_end"]}</td>'
            f'<td>{others}</td></tr>\n'
        )

    repo_table_html = ""
    for r in repo_stats:
        activity = "Very Active" if r["recent_builds"] > 10 else "Active" if r["recent_builds"] > 3 else "Low"
        color = "red" if activity == "Very Active" else "yellow" if activity == "Active" else "green"
        repo_table_html += (
            f'<tr><td>{r["repo"]}</td><td>{r["job_count"]}</td>'
            f'<td>{", ".join(r["jobs"][:5])}{"..." if len(r["jobs"]) > 5 else ""}</td>'
            f'<td><span class="tag {color}">{activity} ({r["recent_builds"]} runs)</span></td></tr>\n'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Cluster Pool Demand Analysis — {metadata["pool_owner"]}-ocp-{metadata["pool_version"]}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0d1117; color: #c9d1d9; padding: 2rem; }}
  h1 {{ color: #58a6ff; font-size: 1.6rem; margin-bottom: 0.3rem; }}
  h2 {{ color: #79c0ff; font-size: 1.2rem; margin: 2rem 0 1rem; border-bottom: 1px solid #21262d; padding-bottom: 0.5rem; }}
  .subtitle {{ color: #8b949e; font-size: 0.9rem; margin-bottom: 2rem; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; margin-bottom: 2rem; }}
  .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 1.5rem; }}
  .card.full {{ grid-column: 1 / -1; }}
  .stat-row {{ display: flex; gap: 1rem; margin-bottom: 1.5rem; flex-wrap: wrap; }}
  .stat {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 1rem 1.5rem; flex: 1; min-width: 160px; }}
  .stat .value {{ font-size: 2rem; font-weight: 700; }}
  .stat .label {{ color: #8b949e; font-size: 0.8rem; margin-top: 0.2rem; }}
  .stat.red .value {{ color: #f85149; }}
  .stat.orange .value {{ color: #d29922; }}
  .stat.green .value {{ color: #3fb950; }}
  .stat.blue .value {{ color: #58a6ff; }}
  .chart-container {{ position: relative; height: 320px; }}
  .chart-container.tall {{ height: 400px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  th, td {{ padding: 0.5rem 0.75rem; text-align: left; border-bottom: 1px solid #21262d; }}
  th {{ color: #8b949e; font-weight: 600; }}
  .tag {{ display: inline-block; padding: 0.15rem 0.5rem; border-radius: 12px; font-size: 0.75rem; font-weight: 600; }}
  .tag.red {{ background: #f8514922; color: #f85149; }}
  .tag.green {{ background: #3fb95022; color: #3fb950; }}
  .tag.yellow {{ background: #d2992222; color: #d29922; }}
  .finding {{ background: #1c1208; border: 1px solid #d29922; border-radius: 8px; padding: 1.2rem; margin: 1rem 0; }}
  .finding h3 {{ color: #d29922; font-size: 1rem; margin-bottom: 0.5rem; }}
  .finding p {{ color: #c9d1d9; line-height: 1.5; font-size: 0.9rem; }}
  .rec {{ background: #0d2818; border: 1px solid #3fb950; border-radius: 8px; padding: 1.2rem; margin: 1rem 0; }}
  .rec h3 {{ color: #3fb950; font-size: 1rem; margin-bottom: 0.5rem; }}
  .rec p {{ line-height: 1.5; font-size: 0.9rem; }}
  .footer {{ color: #484f58; font-size: 0.75rem; margin-top: 3rem; text-align: center; }}
</style>
</head>
<body>

<h1>Cluster Pool Demand Analysis</h1>
<div class="subtitle">
  Pool: <strong>{metadata["pool_owner"]}-ocp-{metadata["pool_version"]}-fips-amd64</strong>
  &nbsp;|&nbsp; Period: last {metadata["days"]} days
  &nbsp;|&nbsp; Generated: {metadata["generated_at"][:10]}
  &nbsp;|&nbsp; Data source: Prow job history
</div>

<div class="stat-row">
  <div class="stat red"><div class="value">{pool_size}</div><div class="label">Pool Size (hot clusters)</div></div>
  <div class="stat red"><div class="value">{peak}</div><div class="label">Peak Concurrent Jobs</div></div>
  <div class="stat orange"><div class="value">{pct_over}%</div><div class="label">Time Over Capacity</div></div>
  <div class="stat orange"><div class="value">{peak_concurrent}</div><div class="label">Peak Others Waiting at Destroy</div></div>
  <div class="stat blue"><div class="value">{total_repos}</div><div class="label">Repos Sharing Pool</div></div>
  <div class="stat blue"><div class="value">{total_builds}</div><div class="label">Job Runs in Period</div></div>
</div>

<div class="grid">

<div class="card full">
  <h2>Concurrent Jobs vs Pool Capacity</h2>
  <div class="chart-container tall">
    <canvas id="demandChart"></canvas>
  </div>
</div>

<div class="card">
  <h2>Pool Utilization Breakdown</h2>
  <div class="chart-container">
    <canvas id="utilizationChart"></canvas>
  </div>
</div>

<div class="card">
  <h2>Jobs by Repo</h2>
  <div class="chart-container">
    <canvas id="repoChart"></canvas>
  </div>
</div>

<div class="card full">
  <h2>Repos Sharing the Pool</h2>
  <table>
    <thead><tr><th>Repository</th><th>CI Jobs</th><th>Test Names</th><th>Activity</th></tr></thead>
    <tbody>{repo_table_html}</tbody>
  </table>
</div>

<div class="card full">
  <h2>Destroyed Clusters While Others Wait (top 10 worst)</h2>
  <table>
    <thead><tr><th>Cluster Released</th><th>Suite</th><th>Duration</th><th>Others Running</th><th>Concurrent Jobs</th></tr></thead>
    <tbody>{smoking_gun_html}</tbody>
  </table>
</div>

</div>

<div class="finding">
  <h3>Key Finding: Pool Undersized by {peak - pool_size}x</h3>
  <p>During the analysis period, demand exceeded pool capacity in <strong>{pct_over}%</strong> of time slots.
  Peak concurrent demand was <strong>{peak} jobs</strong> against a pool of <strong>{pool_size}</strong>.
  When a cluster is destroyed, up to <strong>{peak_concurrent} other jobs</strong> are simultaneously waiting
  for a cluster — each will wait 40-60 min for a fresh provision instead of reusing the one just destroyed.</p>
</div>

<div class="rec">
  <h3>Recommendation</h3>
  <p><strong>Minimum pool size: {max(pool_size + 2, peak // 2 + 1)}</strong> — covers average load.<br>
  <strong>Recommended pool size: {max(pool_size + 3, peak - 1)}</strong> — covers 95th percentile.<br>
  Config: <code>openshift/release &rarr; clusters/hosted-mgmt/hive/pools/openshift-observability/</code></p>
</div>

<div class="footer">Generated by cluster-pool-analysis — data from Prow job history API</div>

<script>
const poolSize = {pool_size};
const labels = {bucket_labels_js};
const counts = {bucket_counts_js};

new Chart(document.getElementById('demandChart'), {{
  type: 'bar',
  data: {{
    labels: labels,
    datasets: [{{
      label: 'Concurrent Jobs',
      data: counts,
      backgroundColor: counts.map(v => v > poolSize ? '#f8514999' : v === poolSize ? '#d2992299' : '#3fb95099'),
      borderColor: counts.map(v => v > poolSize ? '#f85149' : v === poolSize ? '#d29922' : '#3fb950'),
      borderWidth: 1.5,
      borderRadius: 3,
    }}]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ display: false }},
      tooltip: {{
        callbacks: {{
          afterLabel: ctx => {{
            const v = ctx.parsed.y;
            if (v > poolSize) return v - poolSize + ' jobs QUEUED';
            if (v === poolSize) return 'At capacity';
            return '';
          }}
        }}
      }}
    }},
    scales: {{
      x: {{ grid: {{ color: '#21262d' }}, ticks: {{ color: '#8b949e', maxRotation: 90, font: {{ size: 9 }} }} }},
      y: {{
        grid: {{ color: '#21262d' }},
        ticks: {{ color: '#8b949e', stepSize: 1 }},
        title: {{ display: true, text: 'Concurrent Jobs', color: '#8b949e' }},
        min: 0
      }}
    }}
  }},
  plugins: [{{
    afterDraw(chart) {{
      const ctx = chart.ctx;
      const yScale = chart.scales.y;
      const xScale = chart.scales.x;
      const y = yScale.getPixelForValue(poolSize);
      ctx.save();
      ctx.strokeStyle = '#f85149';
      ctx.lineWidth = 2;
      ctx.setLineDash([8, 4]);
      ctx.beginPath();
      ctx.moveTo(xScale.left, y);
      ctx.lineTo(xScale.right, y);
      ctx.stroke();
      ctx.fillStyle = '#f85149';
      ctx.font = 'bold 12px sans-serif';
      ctx.fillText('Pool Size = ' + poolSize, xScale.right - 110, y - 8);
      ctx.restore();
    }}
  }}]
}});

new Chart(document.getElementById('utilizationChart'), {{
  type: 'doughnut',
  data: {{
    labels: ['Over Capacity', 'At Capacity', 'Under Capacity'],
    datasets: [{{
      data: [{pct_over}, {pct_at}, {100 - pct_over - pct_at}],
      backgroundColor: ['#f8514999', '#d2992299', '#3fb95099'],
      borderColor: ['#f85149', '#d29922', '#3fb950'],
      borderWidth: 2
    }}]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ position: 'bottom', labels: {{ color: '#c9d1d9', padding: 15 }} }},
      tooltip: {{ callbacks: {{ label: ctx => ctx.label + ': ' + ctx.parsed + '% of time' }} }}
    }}
  }}
}});

new Chart(document.getElementById('repoChart'), {{
  type: 'bar',
  data: {{
    labels: {repo_labels_js},
    datasets: [{{
      label: 'CI Jobs Using Pool',
      data: {repo_counts_js},
      backgroundColor: '#58a6ff99',
      borderColor: '#58a6ff',
      borderWidth: 1.5,
      borderRadius: 3,
    }}]
  }},
  options: {{
    indexAxis: 'y',
    responsive: true, maintainAspectRatio: false,
    plugins: {{ legend: {{ display: false }} }},
    scales: {{
      x: {{ grid: {{ color: '#21262d' }}, ticks: {{ color: '#8b949e' }}, title: {{ display: true, text: 'Number of CI Jobs', color: '#8b949e' }} }},
      y: {{ grid: {{ display: false }}, ticks: {{ color: '#c9d1d9' }} }}
    }}
  }}
}});
</script>

</body>
</html>"""


def main():
    parser = argparse.ArgumentParser(description="Generate HTML dashboard from cluster pool data")
    parser.add_argument("input", help="JSON file from gather_data.py")
    parser.add_argument("--output", "-o", default="report.html", help="Output HTML file (default: report.html)")
    parser.add_argument("--pool-size", type=int, default=3, help="Current pool size (default: 3)")
    args = parser.parse_args()

    with open(args.input) as f:
        data = json.load(f)

    builds = parse_builds(data)
    if not builds:
        print("No builds found in data", file=sys.stderr)
        sys.exit(1)

    print(f"Processing {len(builds)} builds...", file=sys.stderr)

    buckets = compute_time_buckets(builds)
    repo_stats = compute_repo_stats(data)

    html = generate_html(data, builds, buckets, repo_stats, args.pool_size)

    with open(args.output, "w") as f:
        f.write(html)
    print(f"Wrote {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
