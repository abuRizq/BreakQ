import pandas as pd
from rich.console import Console
from rich.table import Table

from .engine import BacktestResult


def _format_pct(val) -> str:
    return f"{val * 100:,.1f}%"


def _format_float(val) -> str:
    return f"{val:+.2f}"


def _format_money(val) -> str:
    return f"{val:,.2f}"


def generate_detailed_reports(result: BacktestResult, console: Console) -> None:
    if not result.trades:
        return

    df = pd.DataFrame([t.to_dict() for t in result.trades])
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])

    def get_currency(sym):
        for quote in ["USDT", "USDC", "BUSD", "USD"]:
            if sym.endswith(quote):
                return sym[:-len(quote)]
        return sym

    df["currency"] = df["symbol"].apply(get_currency)

    def print_aggregated(title: str, group_cols, sort_col="net_pnl", ascending=False):
        table = Table(title=title)
        
        for c in group_cols:
            table.add_column(c.capitalize(), justify="left")
            
        for c in ["trades", "win rate", "avg R", "net pnl"]:
            table.add_column(c, justify="right")
            
        grouped = df.groupby(group_cols).agg(
            trades=("pnl", "count"),
            wins=("pnl", lambda x: (x > 0).sum()),
            avg_r=("r_multiple", "mean"),
            net_pnl=("pnl", "sum")
        ).reset_index()
        
        grouped["win_rate"] = grouped["wins"] / grouped["trades"]
        
        if sort_col in grouped.columns:
            grouped = grouped.sort_values(sort_col, ascending=ascending)
        
        for _, row in grouped.iterrows():
            row_data = []
            for c in group_cols:
                val = row[c]
                if pd.isna(val):
                    row_data.append("")
                elif isinstance(val, pd.Timestamp):
                    row_data.append(val.strftime("%Y-%m-%d"))
                else:
                    row_data.append(str(val))
                    
            row_data.extend([
                str(int(row["trades"])),
                _format_pct(row["win_rate"]),
                _format_float(row["avg_r"]),
                _format_money(row["net_pnl"])
            ])
            table.add_row(*row_data)
            
        console.print(table)
        console.print()

    print_aggregated("Performance by Symbol", ["symbol"], sort_col="net_pnl", ascending=False)
    print_aggregated("Performance by Strategy per Symbol", ["symbol", "strategy"], sort_col="net_pnl", ascending=False)

    # Only print currency breakdowns if they are actually aggregating multiple symbols per currency
    if df["currency"].nunique() < df["symbol"].nunique():
        print_aggregated("Performance by Currency", ["currency"], sort_col="net_pnl", ascending=False)
        print_aggregated("Performance by Strategy per Currency", ["currency", "strategy"], sort_col="net_pnl", ascending=False)
    
    df["week"] = df["entry_ts"].dt.tz_localize(None).dt.to_period("W").apply(lambda r: r.start_time)
    print_aggregated("Performance by Week", ["week"], sort_col="week", ascending=True)
    
    df["month"] = df["entry_ts"].dt.tz_localize(None).dt.to_period("M").apply(lambda r: r.start_time)
    print_aggregated("Performance by Month", ["month"], sort_col="month", ascending=True)
