"""
grade_importer.py

Usage examples:
  python grade_importer.py --csv results.csv --spreadsheet SPREADSHEET_ID --gcreds sa.json --worksheet "Group A" --activity "Quiz 1"
  python grade_importer.py --csv results.csv --spreadsheet SPREADSHEET_URL --gcreds sa.json --dry-run --fuzzy --only-if-empty

What it does:
 - Reads CSV
 - Chooses source column (Score by default)
 - Chooses identifier (login by default)
 - Selects worksheet (explicit name or auto-detect)
 - Finds matching students (exact first, optional fuzzy fallback)
 - Writes grades to the chosen activity column (optionally create that header)
 - Makes a backup, logs everything, prints statistics
"""

import argparse
import csv
import datetime
import io
import os
import sys
import unicodedata
from collections import defaultdict
from typing import Dict, List, Tuple

import pandas as pd

# optional imports
try:
    import gspread
    from gspread.cell import Cell
    from gspread.utils import rowcol_to_a1
except Exception as e:
    print("Missing dependency gspread. Install with: pip install gspread google-auth")
    raise

# optional fuzzy library
try:
    from rapidfuzz import process, fuzz
    _HAS_RAPIDFUZZ = True
except Exception:
    _HAS_RAPIDFUZZ = False

import difflib
import json
import logging

# -------------------------
# Helpers
# -------------------------

def normalize_text(s: str) -> str:
    """Normalize strings for matching: strip, lower, NFKD remove diacritics."""
    if s is None:
        return ""
    s = str(s)
    s = s.strip()
    # remove unicode diacritics
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()

def find_header_case_insensitive(headers: List[str], candidate: str) -> Tuple[int, str]:
    """
    Return (index, exact_header) if candidate is present case-insensitively in headers.
    If not found, return (-1, None).
    """
    cand_norm = candidate.strip().lower()
    for i, h in enumerate(headers):
        if str(h).strip().lower() == cand_norm:
            return i, headers[i]
    return -1, None

def load_csv_to_df(csv_path: str, encoding='utf-8') -> pd.DataFrame:
    df = pd.read_csv(csv_path, dtype=str, encoding=encoding).fillna("")
    return df

def google_auth_service_account(json_path: str):
    """Authenticate gspread using service account JSON"""
    return gspread.service_account(filename=json_path)

def backup_worksheet_to_csv(worksheet, out_dir: str):
    rows = worksheet.get_all_values()
    if not rows:
        return None
    header = rows[0]
    body = rows[1:]
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_title = "".join(c for c in worksheet.title if c.isalnum() or c in (" ", "-", "_")).strip()[:60]
    filename = os.path.join(out_dir, f"{safe_title}_backup_{ts}.csv")
    os.makedirs(out_dir, exist_ok=True)
    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(body)
    return filename

def build_sheet_df(worksheet, global_header=False):
    """
    Build a DataFrame from sheet student rows (ignoring first 3 header rows).
    Returns DataFrame where columns are auto-numbered (col0, col1,...).
    """
    rows = worksheet.get_all_values()
    if not rows or len(rows) < 4:
        return pd.DataFrame()
    body = rows[3:]  # student rows start at row 4
    num_cols = max(len(r) for r in rows)
    header = [f"col{i}" for i in range(num_cols)]
    header[1] = "login"
    df = pd.DataFrame(body, columns=header)
    return df

def build_activity_map(worksheet):
    """
    Parse the first 3 header rows and return a dict: activity_name -> column_index (1-based, Б only).
    """
    rows = worksheet.get_all_values()
    if len(rows) < 3:
        return {}

    header1 = rows[0]
    header2 = rows[1]
    header3 = rows[2]

    activity_map = {}
    for col_idx, (h1, h2, h3) in enumerate(zip(header1, header2, header3)):
        if h3.strip().lower() == "б":  # only Б columns
            name = h2.strip()
            if name:
                activity_map[name] = col_idx + 1  # gspread is 1-based
    return activity_map


def fuzzy_choice(query: str, choices: List[str], threshold: int = 80) -> Tuple[str, int]:
    """
    Return best match and score, or (None, 0).
    If rapidfuzz is available, use it; otherwise fallback to difflib's ratio-like estimate.
    Choices are assumed to be normalized strings.
    """
    if not choices:
        return None, 0
    if _HAS_RAPIDFUZZ:
        match = process.extractOne(query, choices, scorer=fuzz.ratio)
        if match:
            matched_str, score, _ = match
            return matched_str, int(score)
        return None, 0
    else:
        # difflib: get closest and compute SequenceMatcher ratio * 100
        best = difflib.get_close_matches(query, choices, n=1, cutoff=0.0)
        if not best:
            return None, 0
        candidate = best[0]
        score = int(difflib.SequenceMatcher(None, query, candidate).ratio() * 100)
        if score >= threshold:
            return candidate, score
        else:
            return candidate, score

# -------------------------
# Core flow
# -------------------------

def parse_args():
    p = argparse.ArgumentParser(description="Import grades from CSV into a Google Sheet (by identifier).")
    p.add_argument("--csv", required=True, help="Path to CSV file with scores")
    p.add_argument("--spreadsheet", required=True,
                   help="Google Spreadsheet ID or full URL")
    p.add_argument("--gcreds", required=True, help="Path to Google service account JSON credentials")
    p.add_argument("--worksheet", required=False,
                   help="Worksheet (group) name. If omitted, script tries to auto-detect based on identifiers.")
    p.add_argument("--identifier", default="login", help="Identifier column name in CSV and sheet (default: login)")
    p.add_argument("--sheet-identifier", default=None,
                   help="If sheet identifier column header differs from CSV identifier. If omitted, tries same name, then 'name'.")
    p.add_argument("--score-column", default="Score", help="Column in the CSV to copy (default 'Score')")
    p.add_argument("--activity", required=False,
                   help="Target activity column header in the worksheet to write grades to. If omitted, script will ask interactively.")
    p.add_argument("--create-activity-header", action="store_true",
                   help="If activity header doesn't exist in worksheet, create it (append a new column).")
    p.add_argument("--dry-run", action="store_true", help="Do everything but do not write to the sheet")
    p.add_argument("--only-if-empty", action="store_true",
                   help="Only write to the target cell if it is empty (don't overwrite existing grades)")
    p.add_argument("--force", action="store_true", help="Force overwrite existing target cells (overrides only-if-empty)")
    p.add_argument("--fuzzy", action="store_true", help="Allow fuzzy matching for identifiers (fallback when exact not found)")
    p.add_argument("--fuzzy-threshold", type=int, default=85, help="Fuzzy match score threshold (0-100). Default 85")
    p.add_argument("--log-file", default="grade_import_log.csv", help="Per-row log CSV filename")
    p.add_argument("--backup-dir", default="backups", help="Directory to save backups of worksheet")
    p.add_argument("--no-backup", action="store_true", help="Do not save a backup before modifying the worksheet")
    p.add_argument("--encoding", default="utf-8", help="CSV file encoding (default utf-8)")
    p.add_argument("--verbose", action="store_true", help="Verbose logging")
    args = p.parse_args()
    return args

def main():
    args = parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    # Load CSV
    logging.info("Loading CSV: %s", args.csv)
    try:
        df_csv = load_csv_to_df(args.csv, encoding=args.encoding)
    except Exception as e:
        logging.exception("Failed to read CSV")
        sys.exit(1)

    if df_csv.empty:
        logging.error("CSV appears empty.")
        sys.exit(1)

    # Validate selected CSV columns
    csv_headers = list(df_csv.columns)
    # find identifier column in CSV case-insensitive
    idx_id, csv_identifier_header = find_header_case_insensitive(csv_headers, args.identifier)
    if idx_id == -1:
        logging.error("CSV identifier column '%s' not found among CSV headers: %s", args.identifier, csv_headers)
        sys.exit(1)
    # find score column
    idx_score, csv_score_header = find_header_case_insensitive(csv_headers, args.score_column)
    if idx_score == -1:
        logging.error("CSV score column '%s' not found among CSV headers: %s", args.score_column, csv_headers)
        sys.exit(1)

    logging.info("Using CSV identifier column: '%s', CSV score column: '%s'", csv_identifier_header, csv_score_header)

    # Authenticate Google Sheets
    logging.info("Authenticating Google Sheets using credentials: %s", args.gcreds)
    try:
        gc = google_auth_service_account(args.gcreds)
    except Exception as e:
        logging.exception("Google authentication failed.")
        sys.exit(1)

    # Open spreadsheet
    ss = None
    try:
        if args.spreadsheet.startswith("http"):
            ss = gc.open_by_url(args.spreadsheet)
        else:
            ss = gc.open_by_key(args.spreadsheet)
    except Exception as e:
        logging.exception("Failed to open spreadsheet %s", args.spreadsheet)
        sys.exit(1)

    logging.info("Opened spreadsheet: %s", ss.title)
    worksheets = ss.worksheets()
    ws_titles = [w.title for w in worksheets]
    logging.info("Worksheets in spreadsheet: %s", ws_titles)

    # Choose worksheet (explicit or auto-detect)
    chosen_ws = None
    if args.worksheet:
        # try case-insensitive match
        chosen_name = None
        for t in ws_titles:
            if t.strip().lower() == args.worksheet.strip().lower():
                chosen_name = t
                break
        if not chosen_name:
            logging.error("Worksheet named '%s' not found. Available: %s", args.worksheet, ws_titles)
            sys.exit(1)
        chosen_ws = ss.worksheet(chosen_name)
        logging.info("Using specified worksheet: %s", chosen_ws.title)
    else:
        # Auto-detect: for each worksheet, look for how many CSV identifiers appear in the sheet identifier column
        logging.info("No worksheet specified: attempting auto-detect by matching identifiers across worksheets")
        csv_identifiers = df_csv[csv_identifier_header].astype(str).map(normalize_text).tolist()
        sheet_match_counts = []
        candidate_sheet_dfs = {}
        for w in worksheets:
            df_sheet = build_sheet_df(w)
            candidate_sheet_dfs[w.title] = df_sheet
            if df_sheet.empty:
                sheet_match_counts.append((w.title, 0))
                continue
            # choose sheet identifier column: prefer args.sheet_identifier, else args.identifier, else 'name'
            sheet_headers = list(df_sheet.columns)
            sheet_id_header = None
            if args.sheet_identifier:
                _, sheet_id_header = find_header_case_insensitive(sheet_headers, args.sheet_identifier)
            if sheet_id_header is None:
                _, sheet_id_header = find_header_case_insensitive(sheet_headers, args.identifier)
            if sheet_id_header is None:
                _, sheet_id_header = find_header_case_insensitive(sheet_headers, "name")
            if sheet_id_header is None:
                # no suitable identifier column found in this sheet
                sheet_match_counts.append((w.title, 0))
                continue
            # compute how many CSV identifiers appear exactly in this sheet column
            sheet_ident_norm = df_sheet[sheet_id_header].astype(str).map(normalize_text).tolist()
            sheet_set = set(sheet_ident_norm)
            count = sum(1 for ident in csv_identifiers if ident and ident in sheet_set)
            sheet_match_counts.append((w.title, count))
        # pick best
        sheet_match_counts.sort(key=lambda x: x[1], reverse=True)
        logging.info("Worksheet match counts (top 5): %s", sheet_match_counts[:5])
        best_title, best_count = sheet_match_counts[0]
        if best_count == 0:
            # nothing matched automatically: prompt user to choose
            print("Auto-detect didn't find any exact matches in identifier columns of worksheets.")
            print("Available worksheets:")
            for i, (t, c) in enumerate(sheet_match_counts):
                print(f"  [{i}] {t} (matches: {c})")
            choice = input("Enter worksheet index to use (or exact name): ").strip()
            if choice.isdigit():
                idx = int(choice)
                if 0 <= idx < len(sheet_match_counts):
                    chosen_title = sheet_match_counts[idx][0]
                else:
                    logging.error("Invalid index")
                    sys.exit(1)
            else:
                chosen_title = choice
            # open one with that title (case-insensitive)
            chosen_name = None
            for t in ws_titles:
                if t.strip().lower() == chosen_title.strip().lower():
                    chosen_name = t
                    break
            if not chosen_name:
                logging.error("Worksheet chosen not found. Exiting.")
                sys.exit(1)
            chosen_ws = ss.worksheet(chosen_name)
        else:
            # accept best automatically if it's clearly best OR ask user if ambiguous
            # if top count is unique and >0, choose it
            if len(sheet_match_counts) > 1 and sheet_match_counts[0][1] == sheet_match_counts[1][1]:
                # ambiguous: ask user
                print("Multiple worksheets have equal top match counts. Top matches:")
                for i, (t, c) in enumerate(sheet_match_counts[:5]):
                    print(f"  [{i}] {t} (matches: {c})")
                choice = input("Enter index of worksheet to use (or press Enter to use first): ").strip()
                if choice == "":
                    chosen_title = sheet_match_counts[0][0]
                elif choice.isdigit():
                    chosen_title = sheet_match_counts[int(choice)][0]
                else:
                    chosen_title = choice
            else:
                chosen_title = best_title
            chosen_ws = ss.worksheet(chosen_title)
            logging.info("Auto-detected worksheet: %s (matches: %d)", chosen_ws.title, best_count)

    # Build sheet DataFrame and find sheet identifier header
    df_sheet = build_sheet_df(chosen_ws)
    if df_sheet.empty:
        logging.error("Selected worksheet '%s' appears empty.", chosen_ws.title)
        # still allow if you just want to create header and write
    sheet_headers = list(df_sheet.columns)
    # Determine which column in sheet is the identifier column
    sheet_id_header = None
    if args.sheet_identifier:
        _, sheet_id_header = find_header_case_insensitive(sheet_headers, args.sheet_identifier)
    if sheet_id_header is None:
        _, sheet_id_header = find_header_case_insensitive(sheet_headers, args.identifier)
    if sheet_id_header is None:
        _, sheet_id_header = find_header_case_insensitive(sheet_headers, "name")
    if sheet_id_header is None:
        # no identifier column found; the user must supply one or script will create and abort
        print(f"No identifier column (like '{args.identifier}' or 'name') found in worksheet headers: {sheet_headers}")
        choice = input("Enter the exact header name to use as identifier in sheet, or type 'create' to create a new header: ").strip()
        if choice.lower() == "create":
            # append column header
            new_col_idx = len(sheet_headers) + 1
            new_header = args.identifier
            chosen_ws.update_cell(1, new_col_idx, new_header)
            logging.info("Created new header '%s' at column %d", new_header, new_col_idx)
            df_sheet = build_sheet_df(chosen_ws)
            sheet_headers = list(df_sheet.columns)
            sheet_id_header = new_header
        else:
            sheet_id_header = choice
            if sheet_id_header not in sheet_headers:
                logging.error("Provided identifier header '%s' not found. Exiting.", sheet_id_header)
                sys.exit(1)

    logging.info("Using sheet identifier header: '%s'", sheet_id_header)

    # Determine activity (target) column
    activity_map = build_activity_map(chosen_ws)
    if not activity_map:
        logging.error("No activities with 'Б' columns found in worksheet '%s'.", chosen_ws.title)
        sys.exit(1)

    if args.activity:
        if args.activity not in activity_map:
            logging.error("Activity '%s' not found. Available: %s", args.activity, list(activity_map.keys()))
            sys.exit(1)
        activity_name = args.activity
    else:
        print("Available activities:")
        activity_names = list(activity_map.keys())
        for i, name in enumerate(activity_names):
            print(f"  [{i}] {name}")
        print("filename is ", args.csv)
        choice = input("Enter index of activity to use (or exact name): ").strip()
        if choice == "":
            activity_name = activity_names[0]
        elif choice.isdigit():
            idx = int(choice)
            if 0 <= idx < len(activity_names):
                activity_name = activity_names[idx]
            else:
                logging.error("Invalid activity index. Exiting.")
                sys.exit(1)
        else:
            if choice not in activity_map:
                logging.error("Activity '%s' not found. Available: %s", choice, activity_names)
                sys.exit(1)
            activity_name = choice

    activity_col_index = activity_map[activity_name]
    logging.info("Selected activity '%s' → column %d (Б)", activity_name, activity_col_index)


    logging.info("Will write to worksheet column '%s' (1-based index %d)", activity_name, activity_col_index)

    # Backup worksheet (unless disabled)
    if not args.no_backup and not args.dry_run:
        backup_file = backup_worksheet_to_csv(chosen_ws, args.backup_dir)
        if backup_file:
            logging.info("Saved worksheet backup to %s", backup_file)
        else:
            logging.info("Worksheet backup skipped (empty sheet)")

    # Build mapping from sheet identifiers to list of row numbers + original cell values
    sheet_identifier_values = []
    if df_sheet.empty:
        # no rows -> mapping empty
        mapping: Dict[str, List[int]] = {}
    else:
        # use df_sheet index -> +2 offset because df rows start after header and gspread rows are 1-based: row_index_in_sheet = df_row_index + 2
        sheet_ids_raw = df_sheet[sheet_id_header].astype(str).tolist()
        mapping = defaultdict(list)  # normalized -> list of (row_number, original_value)
        for r_idx, raw in enumerate(sheet_ids_raw):
            row_number = r_idx + 2
            norm = normalize_text(raw)
            mapping[norm].append((row_number, raw))
            sheet_identifier_values.append(norm)

    unique_sheet_id_norms = list(mapping.keys())

    # prepare CSV rows to process
    csv_rows = df_csv.to_dict(orient="records")

    # Prepare audit log rows
    audit_rows = []
    stats = {
        "total": 0,
        "matched_exact": 0,
        "matched_fuzzy": 0,
        "not_found": 0,
        "updated": 0,
        "skipped_existing": 0,
        "overwritten": 0,
        "duplicates_in_sheet": 0
    }

    # Collect updates to apply: dict row_num -> new_value (string)
    updates: Dict[int, str] = {}
    old_values_map: Dict[int, str] = {}  # old values for logging

    # read existing values in target column (to check emptiness, and to log old values)
    sheet_all_values = chosen_ws.get_all_values()
    # Ensure the sheet has enough columns to include the activity column
    max_cols = max(len(r) for r in sheet_all_values) if sheet_all_values else 0
    if activity_col_index > max_cols:
        # some rows may be shorter; but we can still update target cells - gspread will extend columns
        pass
    # gather old values for each possible row number easily by reading column cells
    # We'll fetch entire column values for the activity column to speed up
    column_letter = None
    try:
        column_letter = rowcol_to_a1(1, activity_col_index)[0:-1]  # crude: rowcol_to_a1 returns e.g. "A1" -> remove the row number; but be robust below
    except Exception:
        column_letter = None

    # iterate CSV rows
    for rec in csv_rows:
        stats["total"] += 1
        csv_id_raw = rec.get(csv_identifier_header, "")
        csv_id_norm = normalize_text(csv_id_raw)
        csv_score_val = rec.get(csv_score_header, "")
        action = "not_found"
        matched_rownum = None
        matched_sheet_ident = None
        matched_by = None
        old_value = None

        if csv_id_norm == "":
            action = "no_identifier"
            stats["not_found"] += 1
            audit_rows.append({
                "csv_identifier": csv_id_raw,
                "csv_score": csv_score_val,
                "matched": "",
                "match_type": action,
                "row_in_sheet": "",
                "old_value": "",
                "new_value": ""
            })
            continue

        # Exact match?
        if csv_id_norm in mapping:
            matched_by = "exact"
            matches = mapping[csv_id_norm]  # list of (rownum, original)
            if len(matches) > 1:
                stats["duplicates_in_sheet"] += 1
            # choose first match (could be improved to resolve duplicates)
            matched_rownum, matched_sheet_ident = matches[0]
            stats["matched_exact"] += 1
        else:
            # fuzzy attempt if enabled
            if args.fuzzy:
                match_norm, score = fuzzy_choice(csv_id_norm, unique_sheet_id_norms, threshold=args.fuzzy_threshold)
                if match_norm and score >= args.fuzzy_threshold:
                    matched_by = f"fuzzy({score})"
                    matches = mapping.get(match_norm)
                    if matches:
                        matched_rownum, matched_sheet_ident = matches[0]
                        stats["matched_fuzzy"] += 1
                else:
                    matched_by = None
        if matched_rownum is None:
            action = "not_found"
            stats["not_found"] += 1
            audit_rows.append({
                "csv_identifier": csv_id_raw,
                "csv_score": csv_score_val,
                "matched": "",
                "match_type": action,
                "row_in_sheet": "",
                "old_value": "",
                "new_value": ""
            })
            continue
        matched_rownum += 2

        # Read existing old value at that row, activity column
        try:
            # gspread uses 1-based row/col indices
            old_value = chosen_ws.cell(matched_rownum, activity_col_index).value
        except Exception:
            old_value = ""

        # Decide whether to write
        will_write = False
        if args.force:
            will_write = True
        elif args.only_if_empty:
            will_write = (old_value is None or str(old_value).strip() == "")
        else:
            # default behavior: overwrite if currently empty OR if old_value is empty; otherwise overwrite as well
            # but to be safe, we can default to overwrite (teacher can use --only-if-empty to avoid overwrites)
            will_write = True

        if will_write:
            updates[matched_rownum] = int(csv_score_val)
            old_values_map[matched_rownum] = old_value if old_value is not None else ""
            if args.dry_run:
                # don't actually write
                pass
            else:
                # will batch write later
                pass
            # stats
            stats["updated"] += 1
            if old_value and str(old_value).strip() != "":
                stats["overwritten"] += 1
            audit_type = "updated" if will_write else "skipped"
        else:
            stats["skipped_existing"] += 1
            audit_type = "skipped_existing"

        audit_rows.append({
            "csv_identifier": csv_id_raw,
            "csv_score": csv_score_val,
            "matched": matched_sheet_ident,
            "match_type": matched_by or "exact" if matched_by else "exact",
            "row_in_sheet": matched_rownum,
            "old_value": old_value if old_value is not None else "",
            "new_value": csv_score_val if will_write else ""
        })

    # Perform batch updates (unless dry-run)
    if updates and not args.dry_run:
        # create Cell objects
        cells = []
        for rownum, newval in updates.items():
            cells.append(Cell(rownum, activity_col_index, newval))
        try:
            chosen_ws.update_cells(cells)
            logging.info("Batch updated %d cells on worksheet '%s'.", len(cells), chosen_ws.title)
        except Exception as e:
            logging.exception("Failed to apply updates to the worksheet. No changes were applied.")
            sys.exit(1)
    else:
        if args.dry_run:
            logging.info("Dry-run mode: %d cells would be updated (no changes applied).", len(updates))
        else:
            logging.info("No updates to apply.")

    # Write audit CSV
    try:
        with open(args.log_file, "w", newline="", encoding="utf-8") as f:
            fieldnames = ["csv_identifier", "csv_score", "matched", "match_type", "row_in_sheet", "old_value", "new_value"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for r in audit_rows:
                writer.writerow(r)
        logging.info("Wrote audit log to %s", args.log_file)
    except Exception:
        logging.exception("Failed to write audit log file.")

    # Print summary
    print("\n=== SUMMARY ===")
    print(f"Total CSV rows processed: {stats['total']}")
    print(f"Exact matches: {stats['matched_exact']}")
    print(f"Fuzzy matches: {stats['matched_fuzzy']}")
    print(f"Not found: {stats['not_found']}")
    print(f"Duplicates in sheet (identifier repeated): {stats['duplicates_in_sheet']}")
    print(f"Planned updates (rows): {len(updates)}")
    if not args.dry_run:
        print(f"Applied updates: {stats['updated']}")
        print(f"Overwritten existing cells: {stats['overwritten']}")
        print(f"Skipped (existing cells kept): {stats['skipped_existing']}")
    else:
        print("(dry-run: no changes applied)")

    print(f"Audit log: {args.log_file}")
    if not args.no_backup and not args.dry_run:
        print(f"Backup folder: {args.backup_dir}")
    print("================\n")

if __name__ == "__main__":
    main()
