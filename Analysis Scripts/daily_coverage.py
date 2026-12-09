"""Run: python3 daily_coverage.py. Requires pandas and matplotlib."""
from pathlib import Path
import sqlite3

import matplotlib.pyplot as plt
import pandas as pd

database = Path.home() / "Desktop" / "corpus_temp.db"  # Change this path if needed.
query = """
    SELECT substr(published_at, 1, 10) AS day,
           COUNT(*) AS all_articles,
           SUM(ai_basis = 'influence-operation terms only') AS influence_only,
           SUM(ai_basis = 'AI terms') AS ai_terms
    FROM articles WHERE kept = 1
    GROUP BY day
"""
with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
    daily = pd.read_sql_query(query, db, index_col="day", parse_dates=["day"])

# Include days with no publications before calculating the seven-day mean.
days = pd.date_range("2025-09-01", "2026-03-31")
daily = daily.reindex(days, fill_value=0)
months = days[days.day == 1]
ballots = pd.to_datetime(["2026-03-15", "2026-03-22"])
top = daily["all_articles"].max() + 1  # Use the same scale on all three charts.
groups = {
    "all_articles": "All shortlisted articles",
    "influence_only": "Influence-operation terms only",
    "ai_terms": "AI terms",
}

for column, label in groups.items():
    counts = daily[column]
    fig, ax = plt.subplots(figsize=(8, 3.5), layout="constrained")
    ax.bar(days, counts, width=0.85, color="0.60", label="Daily articles")
    ax.plot(days, counts.rolling(7).mean(), color="black", linewidth=1.5, label="7-day trailing mean")
    ax.vlines(ballots, 0, top, colors="0.35", linestyles="--", linewidth=0.8, label="15 and 22 March ballots")
    ax.set_title(f"2026 French municipal elections · {label} (n = {counts.sum()})", loc="left", fontstyle="italic")
    ax.set(xlabel="Publication date", ylabel="Articles per day", ylim=(0, top))
    ax.margins(x=0)
    ax.set_xticks(months, months.strftime("%b %Y"))
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(loc="upper left", frameon=False, fontsize=9)
    fig.savefig(Path(__file__).with_name(f"daily_{column}.png"), dpi=300)
    plt.close(fig)
