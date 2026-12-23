"""OP-Lottery V2 grouped gross paper results, rebuilt from daily ledgers."""
from decimal import Decimal as D


def bucket(days):
    return 'D0' if days == 0 else 'D1' if days == 1 else 'D2+'


def summarize(rows):
    groups = {name: [] for name in ('D0', 'D1', 'D2+')}
    missing = dict.fromkeys(groups, 0)
    for row in rows:
        if row.get('version') != 2 or 'entered' not in row:
            continue
        name = row['bucket']
        if row['status'] == 'closed' and row.get('long_qty') == 0:
            groups[name].append(D(row['pnl']))
        else:
            missing[name] += 1

    def mean(total, n):
        return str(round(total/n, 2)) if n else None

    result = {}
    for name, values in groups.items():
        wins = [x for x in values if x > 0]
        losses = [-x for x in values if x < 0]
        gp, gl = sum(wins, D(0)), sum(losses, D(0))
        n = len(values)
        result[name] = dict(closed=n, unresolved=missing[name], wins=len(wins),
                            losses=len(losses), flat=n-len(wins)-len(losses),
                            win_pct=mean(D(100)*len(wins), n),
                            avg_win=mean(gp, len(wins)), avg_loss=mean(gl, len(losses)),
                            gross_profit=str(gp), gross_loss=str(gl),
                            pf=mean(gp, gl), pnl=str(gp-gl), expectancy=mean(gp-gl, n))
    return result
