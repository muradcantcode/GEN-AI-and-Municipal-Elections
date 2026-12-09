"""Create coverage charts from corpus.xlsx.

Install dependencies: python3 -m pip install pandas matplotlib openpyxl
Run: python3 cleaned_daily_coverage.py
"""
from pathlib import Path
import re
import unicodedata

import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator
import pandas as pd

# Change this path if the workbook is moved.
workbook = Path.home() / "Desktop/ai_municipales_possible_final/data/corpus.xlsx"
output = Path(__file__).parent / "cleaned_coverage"
output.mkdir(exist_ok=True)
(output / "outlets").mkdir(exist_ok=True)

articles = pd.read_excel(workbook, sheet_name="Articles")
articles = articles[articles["kept"].eq(1)].copy()
articles["date"] = pd.to_datetime(articles["published_at"].astype(str).str[:10], errors="coerce")
if articles["date"].isna().any() or articles["outlet"].isna().any():
    raise ValueError("A shortlisted article has a missing or invalid date or outlet.")
if not articles["ai_basis"].isin(["AI terms", "influence-operation terms only"]).all():
    raise ValueError("An article has an unexpected or missing ai_basis value.")

days = pd.date_range("2025-09-01", "2026-03-31", name="date")
if not articles["date"].between(days[0], days[-1]).all():
    raise ValueError("A shortlisted article falls outside the study period.")
months = pd.date_range(days[0], days[-1], freq="MS")
ballots = pd.to_datetime(["2026-03-15", "2026-03-22"])
all_counts = articles.groupby("date").size().reindex(days, fill_value=0)
max_daily = max(1, all_counts.max() + 1)


def daily_chart(rows, title, filename):
    counts = rows.groupby("date").size().reindex(days, fill_value=0)
    fig, ax = plt.subplots(figsize=(8, 3.5), layout="constrained")
    ax.bar(days, counts, width=.85, color=".6", label="Daily articles")
    ax.plot(days, counts.rolling(7).mean(), color="black", linewidth=1.5, label="7-day trailing mean")
    ax.vlines(ballots, 0, max_daily, colors=".35", linestyles="--", linewidth=.8, label="15 and 22 March ballots")
    ax.set_title(f"{title} (n = {len(rows)})", loc="left", fontstyle="italic")
    ax.set(xlabel="Publication date", ylabel="Articles per day", ylim=(0, max_daily))
    ax.set_xticks(months, months.strftime("%b %Y"))
    ax.margins(x=0)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(loc="upper left", frameon=False, fontsize=9)
    fig.savefig(filename, dpi=300)
    plt.close(fig)


daily_chart(articles, "All shortlisted articles", output / "daily_all.png")
daily_chart(articles[articles["ai_basis"].eq("influence-operation terms only")],
            "Influence-operation terms only", output / "daily_influence_only.png")
daily_chart(articles[articles["ai_basis"].eq("AI terms")],
            "AI terms", output / "daily_ai_terms.png")

for outlet, group in articles.groupby("outlet", sort=True):
    filename = unicodedata.normalize("NFKD", outlet).encode("ascii", "ignore").decode("ascii").lower()
    filename = re.sub(r"[^a-z0-9]+", "_", filename).strip("_")
    daily_chart(group, outlet, output / "outlets" / f"{filename}.png")

totals = articles.groupby("outlet").size().sort_values(ascending=True)
fig, ax = plt.subplots(figsize=(8, 5), layout="constrained")
bars = ax.barh(totals.index, totals.values, color=".45")
ax.bar_label(bars, padding=4)
ax.set(xlabel="Articles", title=f"Articles by outlet, September 2025–March 2026 (n = {len(articles)})")
ax.set_xlim(0, max(totals.max() * 1.15, 1))
ax.xaxis.set_major_locator(MaxNLocator(integer=True))
ax.spines[["top", "right"]].set_visible(False)
fig.savefig(output / "outlet_totals.png", dpi=300)
plt.close(fig)

monthly = (articles.assign(month=articles["date"].dt.to_period("M").astype(str))
           .groupby(["outlet", "month"]).size().unstack(fill_value=0)
           .reindex(index=totals.index[::-1], columns=months.strftime("%Y-%m"), fill_value=0))
fig, ax = plt.subplots(figsize=(9, 5.5), layout="constrained")
heatmap = ax.imshow(monthly.values, cmap="Greys", aspect="auto", vmin=0)
ax.set_xticks(range(len(months)), months.strftime("%b %Y"), rotation=35, ha="right")
ax.set_yticks(range(len(monthly)), monthly.index)
ax.set_title("Articles by outlet and month")
for row in range(len(monthly)):
    for column in range(len(months)):
        count = monthly.iat[row, column]
        ax.text(column, row, str(count), ha="center", va="center",
                color="white" if count > monthly.values.max() / 2 else "black")
fig.colorbar(heatmap, ax=ax, label="Articles")
fig.savefig(output / "outlet_monthly.png", dpi=300)
plt.close(fig)

monthly.to_csv(output / "outlet_monthly.csv", encoding="utf-8-sig")
print(f"Created charts for {len(articles)} articles and {len(totals)} outlets in {output}")
