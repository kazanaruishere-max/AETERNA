# Portfolio Combined Simulation: XAUUSD + NAS100 (2020–2026)

> Verdict: **PORTFOLIO_PASS** | Active Days: `1136` | Daily Return Correlation: `-0.0433`

## Recommended Risk Allocation (Funded 50k Guardrails: p95 DD < 6.0%, p99 Daily Loss < 2.0%)
- **XAUUSD Risk**: `0.2500%` (`n=412` trades)
- **NAS100 Risk**: `0.1500%` (`n=1021` trades)
- **Empirical Net / Max-DD**: `+36.18%` / `3.90%`
- **1,000x Monte Carlo p95 Max-DD**: `5.51%` | **p99 Daily Loss**: `0.41%` | **Worst Day**: `0.56%`

## Scale Sensitivity Table
| Scale | XAU Risk | NAS Risk | Emp Net % | Emp DD % | MC p95 DD % | MC p99 Daily Loss % |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `scale_1.00` | `0.2500%` | `0.1500%` | `+36.18%` | `3.90%` | `5.51%` | `0.41%` |
| `scale_0.85` | `0.2125%` | `0.1275%` | `+30.07%` | `3.32%` | `4.70%` | `0.35%` |
| `scale_0.75` | `0.1875%` | `0.1125%` | `+26.13%` | `2.93%` | `4.16%` | `0.30%` |
| `scale_0.65` | `0.1625%` | `0.0975%` | `+22.31%` | `2.55%` | `3.61%` | `0.26%` |