package sqlgen

import (
	"fmt"
	"strings"
)

// SyncedDatasetRef captures the metadata for a Parquet-synced DuckDB dataset
// referenced by a generated marimo notebook.
type SyncedDatasetRef struct {
	ShortTable   string
	SchemaName   string
	TableName    string
	RelativePath string
	RowCount     int
}

func firstMarimoTable(datasets []SyncedDatasetRef) string {
	for _, ds := range datasets {
		table := strings.TrimSpace(ds.ShortTable)
		if table == "" {
			tableName := strings.TrimSpace(ds.TableName)
			schemaName := strings.TrimSpace(ds.SchemaName)
			if schemaName != "" && tableName != "" {
				table = schemaName + "." + tableName
			} else {
				table = tableName
			}
		}
		if table != "" && strings.TrimSpace(ds.RelativePath) != "" {
			return table
		}
	}
	return ""
}

// BuildMarimoNotebook generates a reactive marimo notebook wired to DuckDB views
// backed by Parquet files discovered dynamically from _studio_data/manifest.json
// and initialized with sql.
func BuildMarimoNotebook(datasets []SyncedDatasetRef, sql string) string {
	var b strings.Builder

	b.WriteString("import marimo\n\n")
	b.WriteString("app = marimo.App(width=\"medium\")\n\n\n")

	// Cell 1: imports and manifest file watcher
	b.WriteString("@app.cell\n")
	b.WriteString("def _():\n")
	b.WriteString("    import json\n")
	b.WriteString("    from pathlib import Path\n")
	b.WriteString("    import duckdb\n")
	b.WriteString("    import marimo as mo\n")
	b.WriteString("    import polars as pl\n\n")
	b.WriteString("    studio_manifest = mo.watch.file(\n")
	b.WriteString("        Path(__file__).resolve().parent / \"_studio_data\" / \"manifest.json\"\n")
	b.WriteString("    )\n")
	b.WriteString("    return (Path, duckdb, json, mo, pl, studio_manifest)\n\n\n")

	// Cell 2: connect DuckDB, mount Parquet datasets from manifest, and render summary
	b.WriteString("@app.cell(hide_code=True)\n")
	b.WriteString("def studio_protected_setup(Path, duckdb, json, mo, studio_manifest):\n")
	b.WriteString("    # Protected Studio setup cell: mounts synced Parquet datasets into DuckDB.\n")
	b.WriteString("    # Avoid editing unless customizing table mounting; use \"Show code\" to inspect.\n")
	b.WriteString("    _notebook_dir = Path(__file__).resolve().parent\n")
	b.WriteString("    _data_dir = (_notebook_dir / \"_studio_data\").resolve()\n")
	b.WriteString("    _manifest_path = Path(studio_manifest())\n")
	b.WriteString("    con = duckdb.default_connection()\n\n")
	b.WriteString("    def _quote_seg(seg: str) -> str:\n")
	b.WriteString("        return '\"' + seg.replace('\"', '\"\"') + '\"'\n\n")
	b.WriteString("    def _quote_ident(ident: str) -> str:\n")
	b.WriteString("        parts = [p for p in ident.split(\".\") if p]\n")
	b.WriteString("        return \".\".join(_quote_seg(p) for p in parts)\n\n")
	b.WriteString("    def _escape_md(val: str) -> str:\n")
	b.WriteString("        return (\n")
	b.WriteString("            val.replace(\"\\r\", \" \")\n")
	b.WriteString("            .replace(\"\\n\", \" \")\n")
	b.WriteString("            .replace(\"|\", r\"\\|\")\n")
	b.WriteString("            .replace(\"`\", \"'\")\n")
	b.WriteString("            .replace(\"[\", r\"\\[\")\n")
	b.WriteString("            .replace(\"]\", r\"\\]\")\n")
	b.WriteString("            .replace(\"<\", \"&lt;\")\n")
	b.WriteString("            .replace(\">\", \"&gt;\")\n")
	b.WriteString("        )\n\n")
	b.WriteString("    _entries = []\n")
	b.WriteString("    if _manifest_path.is_file():\n")
	b.WriteString("        try:\n")
	b.WriteString("            _payload = json.loads(_manifest_path.read_text(encoding=\"utf-8\"))\n")
	b.WriteString("        except (OSError, json.JSONDecodeError, ValueError):\n")
	b.WriteString("            _payload = {}\n")
	b.WriteString("        if isinstance(_payload, dict) and isinstance(_payload.get(\"datasets\"), list):\n")
	b.WriteString("            _entries = _payload[\"datasets\"]\n\n")
	b.WriteString("    _seen_schemas = set()\n")
	b.WriteString("    _active_views = set()\n")
	b.WriteString("    _md_lines = []\n")
	b.WriteString("    for _entry in _entries:\n")
	b.WriteString("        if not isinstance(_entry, dict):\n")
	b.WriteString("            continue\n")
	b.WriteString("        _short_raw = _entry.get(\"short_table\")\n")
	b.WriteString("        _schema_raw = _entry.get(\"schema_name\")\n")
	b.WriteString("        _table_raw = _entry.get(\"table_name\")\n")
	b.WriteString("        _rel_raw = _entry.get(\"relative_path\")\n")
	b.WriteString("        _short = _short_raw.strip() if isinstance(_short_raw, str) else \"\"\n")
	b.WriteString("        _schema = _schema_raw.strip() if isinstance(_schema_raw, str) else \"\"\n")
	b.WriteString("        _table_name = _table_raw.strip() if isinstance(_table_raw, str) else \"\"\n")
	b.WriteString("        _rel = _rel_raw.strip() if isinstance(_rel_raw, str) else \"\"\n")
	b.WriteString("        _table = _short\n")
	b.WriteString("        if not _table:\n")
	b.WriteString("            _table = f\"{_schema}.{_table_name}\" if _schema and _table_name else _table_name\n")
	b.WriteString("        if not _table or not _rel:\n")
	b.WriteString("            continue\n")
	b.WriteString("        try:\n")
	b.WriteString("            _pq = (_notebook_dir / _rel).resolve()\n")
	b.WriteString("        except (OSError, ValueError):\n")
	b.WriteString("            continue\n")
	b.WriteString("        if not _pq.is_relative_to(_data_dir) or not _pq.is_file():\n")
	b.WriteString("            continue\n")
	b.WriteString("        if _schema and _table_name:\n")
	b.WriteString("            _quoted_table = f\"{_quote_seg(_schema)}.{_quote_seg(_table_name)}\"\n")
	b.WriteString("            _schema_key = _schema\n")
	b.WriteString("            _quoted_schema = _quote_seg(_schema)\n")
	b.WriteString("            _view_name = _table_name\n")
	b.WriteString("        else:\n")
	b.WriteString("            _quoted_table = _quote_ident(_table)\n")
	b.WriteString("            _schema_key = _table.rsplit(\".\", 1)[0].strip() if \".\" in _table else \"\"\n")
	b.WriteString("            _quoted_schema = _quote_ident(_schema_key) if _schema_key else \"\"\n")
	b.WriteString("            _view_name = _table.rsplit(\".\", 1)[1].strip() if \".\" in _table else _table\n")
	b.WriteString("        if not _quoted_table:\n")
	b.WriteString("            continue\n")
	b.WriteString("        if _quoted_schema and _schema_key not in _seen_schemas:\n")
	b.WriteString("            _seen_schemas.add(_schema_key)\n")
	b.WriteString("            con.execute(f\"CREATE SCHEMA IF NOT EXISTS {_quoted_schema}\")\n")
	b.WriteString("        _escaped_path = _pq.as_posix().replace(\"'\", \"''\")\n")
	b.WriteString("        con.execute(\n")
	b.WriteString("            f\"CREATE OR REPLACE VIEW {_quoted_table} AS SELECT * FROM read_parquet('{_escaped_path}')\"\n")
	b.WriteString("        )\n")
	b.WriteString("        _active_views.add(((_schema_key or \"main\").lower(), _view_name.lower()))\n")
	b.WriteString("        if not _md_lines:\n")
	b.WriteString("            _md_lines.extend([\n")
	b.WriteString("                \"### Available datasets\",\n")
	b.WriteString("                \"\",\n")
	b.WriteString("                \"| Table | Rows | File |\",\n")
	b.WriteString("                \"| --- | ---: | --- |\",\n")
	b.WriteString("            ])\n")
	b.WriteString("        _rows_raw = _entry.get(\"row_count\")\n")
	b.WriteString("        _row_count = _rows_raw if isinstance(_rows_raw, int) and not isinstance(_rows_raw, bool) else 0\n")
	b.WriteString("        _md_lines.append(\n")
	b.WriteString("            f\"| `{_escape_md(_table)}` | {_row_count} | `{_escape_md(_rel)}` |\"\n")
	b.WriteString("        )\n\n")
	b.WriteString("    for _vs, _vn, _vsql in con.execute(\n")
	b.WriteString("        \"SELECT schema_name, view_name, sql FROM duckdb_views() WHERE NOT internal\"\n")
	b.WriteString("    ).fetchall():\n")
	b.WriteString("        if \"_studio_data/\" in (_vsql or \"\") and (_vs.lower(), _vn.lower()) not in _active_views:\n")
	b.WriteString("            con.execute(f\"DROP VIEW IF EXISTS {_quote_seg(_vs)}.{_quote_seg(_vn)}\")\n\n")
	b.WriteString("    _md = \"\\n\".join(_md_lines) if _md_lines else \"No datasets synced yet.\"\n")
	b.WriteString("    _footer = \"\\n\\n*Auto-managed by Datagrunt Studio (code hidden). Use **Show code** on this cell to inspect or edit.*\"\n")
	b.WriteString("    mo.callout(\n")
	b.WriteString("        mo.md(_md + _footer),\n")
	b.WriteString("        kind=\"neutral\",\n")
	b.WriteString("        title=\"Protected · Studio Dataset Bridge\",\n")
	b.WriteString("    )\n")
	b.WriteString("    return (con,)\n\n\n")

	// Cell 3: execute initial SQL query via mo.sql without f-string interpolation
	query := strings.TrimSpace(sql)
	if query == "" {
		if firstTable := firstMarimoTable(datasets); firstTable != "" {
			query = fmt.Sprintf("SELECT * FROM %s LIMIT 100", QuoteIdent(firstTable))
		} else {
			query = "SELECT 1"
		}
	}

	b.WriteString("@app.cell\n")
	b.WriteString("def _(con, mo):\n")
	b.WriteString("    df = mo.sql(\n")
	b.WriteString("        \"\"\"\n")
	b.WriteString(escapePythonTripleQuoted(query))
	b.WriteString("\n\"\"\",\n")
	b.WriteString("        engine=con,\n")
	b.WriteString("    )\n")
	b.WriteString("    return (df,)\n\n\n")

	b.WriteString("if __name__ == \"__main__\":\n")
	b.WriteString("    app.run()\n")

	return b.String()
}
