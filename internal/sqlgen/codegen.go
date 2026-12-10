package sqlgen

import (
	"fmt"
	"strings"
)

// DatasetRef captures the minimal metadata needed to emit reproducible Python code.
type DatasetRef struct {
	Name       string
	SourceType string
	ShortTable string
	Sheet      string
}

// BuildPythonSnippet generates a standalone Datagrunt + DuckDB Python script
// reproducing the user's current datasets and SQL transform.
func BuildPythonSnippet(datasets []DatasetRef, sql string) string {
	var b strings.Builder
	b.WriteString("import duckdb\n")
	b.WriteString("from datagrunt import CSVReader, ExcelReader, ParquetReader\n\n")
	b.WriteString("con = duckdb.connect()\n")

	for _, ds := range datasets {
		table := ds.ShortTable
		if idx := strings.LastIndex(table, "."); idx >= 0 {
			schema := table[:idx]
			fmt.Fprintf(&b, "con.execute(%q)\n", fmt.Sprintf("CREATE SCHEMA IF NOT EXISTS %s", QuoteIdent(schema)))
		}
		switch ds.SourceType {
		case "excel":
			if ds.Sheet != "" {
				fmt.Fprintf(&b, "_df = ExcelReader(%q).to_dataframe(sheet=%q)\n", ds.Name, ds.Sheet)
			} else {
				fmt.Fprintf(&b, "_df = ExcelReader(%q).to_dataframe()\n", ds.Name)
			}
		case "parquet":
			fmt.Fprintf(&b, "_df = ParquetReader(%q).to_dataframe()\n", ds.Name)
		case "query", "sql":
			continue
		default:
			fmt.Fprintf(&b, "_df = CSVReader(%q, engine=\"polars\").to_dataframe()\n", ds.Name)
		}
		fmt.Fprintf(&b, "con.register(\"_tmp\", _df)\n")
		fmt.Fprintf(&b, "con.execute(%q)\n", fmt.Sprintf("CREATE OR REPLACE TABLE %s AS SELECT * FROM _tmp", QuoteIdent(table)))
	}

	b.WriteString("\nsql = \"\"\"\n")
	trimmed := strings.TrimSpace(sql)
	if trimmed == "" {
		trimmed = "SELECT 1"
	}
	b.WriteString(escapePythonTripleQuoted(trimmed))
	b.WriteString("\n\"\"\"\n\n")
	b.WriteString("result = con.sql(sql).pl()\n")
	b.WriteString("print(result)\n")
	return b.String()
}

func escapePythonTripleQuoted(s string) string {
	escaped := strings.ReplaceAll(s, `\`, `\\`)
	escaped = strings.ReplaceAll(escaped, `"""`, `\"\"\"`)
	return escaped
}
