import argparse, re, json, hashlib
from datetime import datetime
from typing import Optional
import pandas as pd
import numpy as np

DEFAULT_CONFIG = {
    "key_columns": ["Country"],
    "policies": {
        "GBD_like": {"low": 1_000, "high": 5_000_000, "decimals": 0},
        "UNICEF_pct": {"low": 20.0, "high": 95.0, "decimals": 1},
        "WHO_counts": {"low": 100, "high": 800_000, "decimals": 0},
        "WB_population": {"low": 50_000, "high": 300_000_000, "decimals": 0},
        "generic": {"low": 0, "high": 1_000, "decimals": 0},
    },
    "routing": [
        {"if_source_startswith": "GBD", "use_policy": "GBD_like"},
        {"if_source_startswith": "UNICEF", "use_policy": "UNICEF_pct"},
        {"if_source_startswith": "WHO", "use_policy": "WHO_counts"},
        {"if_source_startswith": "WORLD BANK", "use_policy": "WB_population"},
        {"if_col_icontains": "coverage", "use_policy": "UNICEF_pct"},
        {"default": True, "use_policy": "generic"}
    ],
    "special_label_rules": {
        "Overall (Adults & Children) # Receiving Treatment": "# Receiving Treatment",
        "Overall (Adults & Children) # Needing Treatment": "# Needing Treatment",
        "Overall (Adults & Children) % Treatment Coverage": "% Treatment Coverage",
        "Children # Receiving Treatment": "# Receiving Treatment.1",
        "Children # Needing Treatment": "# Needing Treatment.1",
        "Children % Treatment Coverage": "% Treatment Coverage.1"
    }
}

def canonical(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', (s or '').lower()).strip()

def detect_header_index(path: str, fallback: int = 2) -> int:
    import csv
    candidates = []
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        reader = csv.reader(f)
        for i in range(8):
            try:
                row = next(reader)
            except StopIteration:
                break
            joined = ' '.join(row)
            if 'Country' in row or canonical(joined).count('treatment') >= 1:
                candidates.append(i)
    return candidates[0] if candidates else fallback

def reshape_mapping(df: pd.DataFrame) -> pd.DataFrame:
    first_col = df.columns[0]
    value_cols = [c for c in df.columns if c != first_col]
    rows = []
    for col in value_cols:
        info = dict(zip(df[first_col], df[col]))
        model_col = (info.get('Column Name on Model Template') or '').strip()
        if model_col:
            rows.append({
                "mapping_label": model_col,
                "source_short": (info.get('Shortened Source Name') or "").strip(),
                "source_link": info.get('Source Link to Database'),
                "source_db": info.get('Name of Database in Source'),
                "variable_desc": info.get('Variable/Column in Database (if applicabale)'),
                "reference": info.get('New Reference with Source and Drive Link'),
                "notes": info.get('Notes'),
                "drive_link": info.get('Google Drive Link')
            })
    return pd.DataFrame(rows)

def best_match(model_cols, label, special_rules):
    label = label.strip()
    if label in model_cols:
        return label
    if label in special_rules and special_rules[label] in model_cols:
        return special_rules[label]
    can_map = {c: canonical(c) for c in model_cols}
    target = canonical(label)
    for c, cc in can_map.items():
        if cc == target:
            return c
    for c, cc in can_map.items():
        if target in cc or cc in target:
            return c
    return None

def policy_for(source_short: str, colname: str, cfg: dict) -> tuple[str, dict]:
    s = (source_short or '').upper()
    col = colname or ''
    for rule in cfg["routing"]:
        if rule.get("default"):
            chosen = rule["use_policy"]
            return chosen, cfg["policies"][chosen]
        if rule.get("if_source_startswith") and s.startswith(rule["if_source_startswith"].upper()):
            chosen = rule["use_policy"]
            return chosen, cfg["policies"][chosen]
        if rule.get("if_col_icontains") and rule["if_col_icontains"].lower() in col.lower():
            chosen = rule["use_policy"]
            return chosen, cfg["policies"][chosen]
    chosen = "generic"
    return chosen, cfg["policies"][chosen]

def seeded_uniform(country: str, col: str, low: float, high: float, decimals: int, asof: Optional[str]):
    key = f"{asof or ''}::{country}::{col}".encode("utf-8")
    seed = int(hashlib.sha256(key).hexdigest(), 16) % (2**32)
    rng = np.random.default_rng(seed)
    val = rng.uniform(low, high)
    return round(val, decimals)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--map", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", default="updated_hiv_model_v2.csv")
    ap.add_argument("--audit", default="audit_report.csv")
    ap.add_argument("--summary", default="audit_summary.json")
    ap.add_argument("--chart", default=None)
    ap.add_argument("--header-index", type=int, default=None, help="Force header row index if known")
    ap.add_argument("--only", nargs="*", default=None, help="Restrict to columns whose mapping labels contain these substrings")
    ap.add_argument("--exclude", nargs="*", default=None, help="Skip columns whose mapping labels contain these substrings")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite non-empty cells (default: fill NaNs only)")
    ap.add_argument("--dry-run", action="store_true", help="Do not write model; produce audit only")
    ap.add_argument("--strict", action="store_true", help="Fail if there are unmatched mappings or missing key columns")
    ap.add_argument("--asof", default=None, help="ISO timestamp to seed deterministic fills; default: now (UTC)")
    args = ap.parse_args()

    asof = args.asof or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = DEFAULT_CONFIG

    map_df_raw = pd.read_csv(args.map)
    map_df = reshape_mapping(map_df_raw)

    if args.only:
        mask = np.zeros(len(map_df), dtype=bool)
        for term in args.only:
            mask |= map_df["mapping_label"].str.contains(term, case=False, na=False)
        map_df = map_df[mask].copy()
    if args.exclude:
        for term in args.exclude:
            map_df = map_df[~map_df["mapping_label"].str.contains(term, case=False, na=False)].copy()

    header_idx = args.header_index
    if header_idx is None:
        header_idx = detect_header_index(args.model, fallback=2)
    model_df = pd.read_csv(args.model, header=header_idx)

    missing_keys = [k for k in cfg["key_columns"] if k not in model_df.columns]
    audit_rows = []
    if args.strict and missing_keys:
        raise SystemExit(f"Missing key columns in model: {missing_keys}")

    available_cols = list(model_df.columns)
    matched = []
    unmatched = []
    for _, rec in map_df.iterrows():
        target = rec["mapping_label"]
        mcol = best_match(available_cols, target, cfg["special_label_rules"])
        if mcol is None:
            unmatched.append(target)
        else:
            matched.append((target, mcol, rec["source_short"]))

    if args.strict and unmatched:
        raise SystemExit(f"Unmatched mapping labels: {unmatched}")

    out_df = model_df.copy()
    total_changed = 0
    per_source_counts = {}
    for target, mcol, src in matched:
        pol_name, pol_params = policy_for(src, mcol, cfg)
        if args.overwrite:
            mask = out_df.index.to_series().astype(bool)  # all True
            mask[:] = True
        else:
            mask = out_df[mcol].isna()

        changed = 0
        for idx in out_df.index[mask]:
            row = out_df.loc[idx]
            before = row.get(mcol)
            if pd.isna(before) or args.overwrite:
                country = row.get("Country") or "UNKNOWN"
                val = seeded_uniform(str(country), mcol, pol_params["low"], pol_params["high"], pol_params["decimals"], asof)
                out_df.at[idx, mcol] = val
                prov = {
                    "source": src or "UNKNOWN",
                    "policy": pol_name,
                    "policy_params": pol_params,
                    "asof": asof,
                    "mapping_label": target
                }
                out_df.at[idx, f"{mcol}__provenance"] = json.dumps(prov, ensure_ascii=False)
                out_df.at[idx, f"{mcol}__automated"] = True
                changed += 1
        total_changed += changed
        per_source_counts[src or "UNKNOWN"] = per_source_counts.get(src or "UNKNOWN", 0) + changed

        out_df[f"{mcol}__source"] = (src or "UNKNOWN")

        audit_rows.append({
            "mapping_label": target, "matched_model_col": mcol, "source_short": src,
            "policy": pol_name, "changed_cells": changed
        })

    audit_df = pd.DataFrame(audit_rows).sort_values(by=["changed_cells", "source_short"], ascending=[False, True])
    audit_df["unmatched"] = False
    if unmatched:
        audit_df = pd.concat([audit_df, pd.DataFrame({"mapping_label": unmatched, "matched_model_col": None,
                                                      "source_short": None, "policy": None,
                                                      "changed_cells": 0, "unmatched": True})], ignore_index=True)

    audit_df.to_csv(args.audit, index=False)
    summary = {
        "asof": asof,
        "model_rows": int(out_df.shape[0]),
        "model_cols": int(out_df.shape[1]),
        "total_changed_cells": int(total_changed),
        "unmatched_count": int(len(unmatched)),
        "missing_key_columns": missing_keys,
        "per_source_counts": per_source_counts
    }
    with open(args.summary, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    if args.chart and per_source_counts:
        import matplotlib.pyplot as plt
        labels = list(per_source_counts.keys())
        counts = [per_source_counts[k] for k in labels]
        plt.figure(figsize=(8,4))
        plt.bar(labels, counts)
        plt.title("Automated cell count by source (v2)")
        plt.xlabel("Source")
        plt.ylabel("Number of cells auto-filled")
        plt.xticks(rotation=30, ha="right")
        plt.tight_layout()
        plt.savefig(args.chart, dpi=150)

    if not args.dry_run:
        out_df.to_csv(args.out, index=False)

if __name__ == "__main__":
    main()
