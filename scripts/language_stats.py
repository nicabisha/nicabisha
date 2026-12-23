"""Render your GitHub language distribution as ASCII art inside README.md.

Queries the GraphQL API as the token's owner. By default only public repos
count; pass --include-private to count private repos too. Only aggregate
language names + percentages end up in the README - never repo names or
code. The token is read from the GH_PAT environment variable (fine-grained
PAT, "All repositories", Metadata: read-only).
"""

import argparse
import html
import json
import os
import re
import urllib.request
from pathlib import Path

API_URL = "https://api.github.com/graphql"
README = Path("README.md")
ORGS = ["seas-tools"]  # organizations whose repos should also be counted
TOP_N = 3          # languages shown individually; the rest collapse into "Other"
MIN_SLICE = 0.005  # languages under 0.5% get folded into "Other"
BAR_W = 14         # width of each bar, in characters
MAX_NAME_W = 16    # longest language name before truncation

STATS_BLOCK = re.compile(r"(<!-- stats:start -->)(.*?)(<!-- stats:end -->)", re.DOTALL)

QUERY = """
query($after: String) {
  viewer {
    repositories(ownerAffiliations: OWNER, first: 100, after: $after, isFork: false) {
      pageInfo { hasNextPage endCursor }
      nodes {
        isPrivate
        languages(first: 100) {
          edges { size node { name } }
        }
      }
    }
  }
}
"""


ORG_QUERY = """
query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after, isFork: false) {
      pageInfo { hasNextPage endCursor }
      nodes {
        isPrivate
        languages(first: 100) {
          edges { size node { name } }
        }
      }
    }
  }
}
"""


CONTRIBUTIONS_QUERY = """
query {
  viewer {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays { contributionCount }
        }
      }
    }
  }
}
"""


def fetch_page(token, query, variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "language-stats-readme",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req) as res:
        payload = json.load(res)
    if payload.get("errors"):
        raise SystemExit(f"GitHub API error: {payload['errors'][0].get('message')}")
    return payload["data"]


def collect_repos(token, query, base_vars, extract, totals, include_private):
    """Paginate a repository connection and add language bytes into totals."""
    after = None
    repo_count = 0
    while True:
        data = fetch_page(token, query, {**base_vars, "after": after})
        page = extract(data)
        if page is None:
            return repo_count
        for repo in page["nodes"]:
            if repo["isPrivate"] and not include_private:
                continue
            edges = repo["languages"]["edges"]
            if not edges:
                continue
            repo_count += 1
            for edge in edges:
                name = edge["node"]["name"]
                totals[name] = totals.get(name, 0) + edge["size"]
        if page["pageInfo"]["hasNextPage"]:
            after = page["pageInfo"]["endCursor"]
        else:
            return repo_count


def collect(token, include_private):
    """Sum language bytes across your repos and configured orgs."""
    totals = {}
    repo_count = collect_repos(
        token,
        QUERY,
        {},
        lambda d: d["viewer"]["repositories"],
        totals,
        include_private,
    )
    for org in ORGS:
        repo_count += collect_repos(
            token,
            ORG_QUERY,
            {"org": org},
            lambda d: d["organization"]["repositories"] if d["organization"] else None,
            totals,
            include_private,
        )
    return totals, repo_count


def rank(totals):
    """Return [(name, fraction), ...] with tail languages grouped as Other."""
    total = sum(totals.values())
    if total == 0:
        return []
    items = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    shown, other = [], 0.0
    for name, size in items:
        frac = size / total
        if len(shown) < TOP_N and frac >= MIN_SLICE:
            shown.append((name, frac))
        else:
            other += frac
    if other > 0:
        shown.append(("Other", other))
    return shown


def bar(frac):
    """Render a fraction as a BAR_W-wide bar of blocks, padded with spaces."""
    filled = max(round(frac * BAR_W), 1)  # at least one block so 0.x% stays visible
    return "█" * filled + " " * (BAR_W - filled)


def fit_name(name, width):
    """Truncate a name so it fits its column, keeping the ellipsis tidy."""
    if len(name) <= width:
        return name
    return name[: width - 1].rstrip(" .,;:-") + "…"


def fetch_contributions(token):
    """Return (contributions in the past year, longest day streak)."""
    data = fetch_page(token, CONTRIBUTIONS_QUERY, {})
    cal = data["viewer"]["contributionsCollection"]["contributionCalendar"]
    best = cur = 0
    for week in cal["weeks"]:
        for day in week["contributionDays"]:
            cur = cur + 1 if day["contributionCount"] > 0 else 0
            best = max(best, cur)
    return cal["totalContributions"], best


def render_ascii(rankings, repo_count, contribs, streak):
    """Return the chart as a list of plain text lines."""
    if not rankings:
        return [f"projects · no data across {repo_count} repos yet"]
    name_w = min(max(len(name) for name, _ in rankings), MAX_NAME_W)
    bar_w = name_w + 2 + BAR_W + 2 + 6
    # header: labels left-aligned, values right-aligned to the chart's edge
    label_w = max(len(s) for s in ("contribs", "streak", "projects"))
    COLON_SHIFT = 2  # gap between the labels and the aligned colon column
    header = [
        ("contribs", f"{contribs:,} past year"),
        ("streak", f"{streak} days"),
        ("projects", f"{repo_count} {'repo' if repo_count == 1 else 'repos'}"),
    ]
    colon_col = label_w + COLON_SHIFT
    val_w = max(max(len(v) for _, v in header), bar_w - colon_col - 2)
    bar_w = max(bar_w, colon_col + 2 + val_w)  # header can widen a tiny panel
    lines = [
        f"{label:<{colon_col}}: {value:>{val_w}}" for label, value in header
    ]
    lines.append("─" * bar_w)  # separator, same width as the panel
    for name, frac in rankings:
        pct = f"{frac * 100:.1f}%"
        lines.append(f"{fit_name(name, name_w):<{name_w}}  {bar(frac)}  {pct:>6}")
    # the table cell centers each line, so pad everything to one width or
    # short lines (contribs/streak/projects) get individually re-centered
    width = max(len(line) for line in lines)
    return [line.ljust(width) for line in lines]


def write_readme(lines):
    """Replace the text between the stats markers in README.md."""
    readme = README.read_text(encoding="utf-8")
    match = STATS_BLOCK.search(readme)
    if not match:
        raise SystemExit(
            "stats markers not found in README.md. Add a pair of them where "
            "the chart should go:\n"
            "  <!-- stats:start -->\n  <!-- stats:end -->"
        )
    # Chart living in the stats cell of the character-card table: the cell
    # centers it (align/valign on the td), so no wrapper of its own. Spaces
    # must be &nbsp; or HTML collapses them and the columns lose alignment;
    # lines join on one source line so no stray whitespace can sneak in.
    chart = "<br>".join(html.escape(line).replace(" ", "&nbsp;") for line in lines)
    block = (
        "<!-- stats:start -->\n"
        f"        <samp>{chart}</samp>\n"
        "        <!-- stats:end -->"
    )
    README.write_text(
        readme[: match.start()] + block + readme[match.end() :],
        encoding="utf-8",
        newline="\n",
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--include-private",
        action="store_true",
        help="count private repos too (default: public repos only)",
    )
    args = parser.parse_args()

    token = os.environ.get("GH_PAT")
    if not token:
        raise SystemExit(
            "GH_PAT is not set. Create a fine-grained personal access token "
            '(all repositories, permission "Metadata: read-only"), then expose '
            "it as this script's GH_PAT environment variable (locally) or as an "
            "Actions secret (in the workflow)."
        )

    totals, repo_count = collect(token, args.include_private)
    rankings = rank(totals)
    contribs, streak = fetch_contributions(token)
    write_readme(render_ascii(rankings, repo_count, contribs, streak))

    scope = "all repos" if args.include_private else "public repos only"
    print(f"Updated {README} ({repo_count} {scope}, {len(rankings)} languages)")


if __name__ == "__main__":
    main()
