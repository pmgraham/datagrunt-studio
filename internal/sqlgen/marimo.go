package sqlgen

import (
	"fmt"
	"strconv"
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

// BuildMarimoNotebook generates a reactive marimo notebook wired to DuckDB views
// backed by Parquet files alongside the notebook and initialized with sql.
func BuildMarimoNotebook(datasets []SyncedDatasetRef, sql string) string {
	var b strings.Builder

	b.WriteString("import marimo\n\n")
	b.WriteString("app = marimo.App(width=\"medium\")\n\n\n")

	// Cell 1: imports
	b.WriteString("@app.cell\n")
	b.WriteString("def _():\n")
	b.WriteString("    import marimo as mo\n")
	b.WriteString("    import duckdb\n")
	b.WriteString("    import polars as pl\n")
	b.WriteString("    from pathlib import Path\n")
	b.WriteString("    return (Path, duckdb, mo, pl)\n\n\n")

	// Cell 2: connect DuckDB, mount synced Parquet datasets as views, and render summary
	b.WriteString("@app.cell\n")
	b.WriteString("def _(Path, duckdb, mo):\n")
	b.WriteString("    _notebook_dir = Path(__file__).resolve().parent\n")
	b.WriteString("    con = duckdb.connect()\n")

	seenSchemas := make(map[string]bool)
	firstTable := ""
	mdLines := make([]string, 0, len(datasets)+4)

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

		schema := strings.TrimSpace(ds.SchemaName)
		if schema == "" {
			if idx := strings.LastIndex(table, "."); idx >= 0 {
				schema = strings.TrimSpace(table[:idx])
			}
		}
		if schema != "" && !seenSchemas[schema] {
			seenSchemas[schema] = true
			stmt := fmt.Sprintf("CREATE SCHEMA IF NOT EXISTS %s", QuoteIdent(schema))
			fmt.Fprintf(&b, "    con.execute(%s)\n", strconv.Quote(stmt))
		}

		relPath := strings.TrimSpace(ds.RelativePath)
		if table == "" || relPath == "" {
			continue
		}
		if firstTable == "" {
			firstTable = table
		}

		fmt.Fprintf(&b, "    _path = (_notebook_dir / %s).as_posix().replace(\"'\", \"''\")\n", strconv.Quote(relPath))
		viewPrefix := fmt.Sprintf("CREATE OR REPLACE VIEW %s AS SELECT * FROM read_parquet('", QuoteIdent(table))
		fmt.Fprintf(&b, "    con.execute(%s + _path + \"')\")\n", strconv.Quote(viewPrefix))

		if len(mdLines) == 0 {
			mdLines = append(mdLines,
				"### Available datasets",
				"",
				"| Table | Rows | File |",
				"| --- | ---: | --- |",
			)
		}
		mdLines = append(mdLines, fmt.Sprintf(
			"| `%s` | %d | `%s` |",
			escapeMarkdownCell(table),
			ds.RowCount,
			escapeMarkdownCell(relPath),
		))
	}

	if len(mdLines) == 0 {
		b.WriteString("    mo.md(\"No datasets synced yet.\")\n")
	} else {
		fmt.Fprintf(&b, "    mo.md(%s)\n", strconv.Quote(strings.Join(mdLines, "\n")))
	}
	b.WriteString("    return (con,)\n\n\n")

	// Cell 3: execute initial SQL query via mo.sql without f-string interpolation
	query := strings.TrimSpace(sql)
	if query == "" {
		if firstTable != "" {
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

func escapeMarkdownCell(s string) string {
	return strings.NewReplacer(
		"\r", " ",
		"\n", " ",
		"|", `\|`,
		"`", "'",
		"[", `\[`,
		"]", `\]`,
		"<", "&lt;",
		">", "&gt;",
	).Replace(s)
}
