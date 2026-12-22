package sqlgen_test

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
)

func compileCheckPython(t *testing.T, source string) {
	t.Helper()
	pyBin, err := exec.LookPath("python3")
	if err != nil {
		return
	}
	tmpPath := filepath.Join(t.TempDir(), "notebook.py")
	if err := os.WriteFile(tmpPath, []byte(source), 0o600); err != nil {
		t.Fatalf("write temp notebook: %v", err)
	}
	if out, err := exec.Command(pyBin, "-m", "py_compile", tmpPath).CombinedOutput(); err != nil {
		t.Fatalf("python3 -m py_compile failed: %v\noutput:\n%s\nsource:\n%s", err, string(out), source)
	}
}

func TestBuildMarimoNotebookStructureAndMultipleSchemas(t *testing.T) {
	datasets := []sqlgen.SyncedDatasetRef{
		{
			ShortTable:   "imported.raw_sales_data",
			SchemaName:   "imported",
			TableName:    "raw_sales_data",
			RelativePath: "datasets/imported/raw_sales_data.parquet",
			RowCount:     120,
		},
		{
			ShortTable:   "imported.region_master",
			SchemaName:   "imported",
			TableName:    "region_master",
			RelativePath: "datasets/imported/region_master.parquet",
			RowCount:     5,
		},
		{
			ShortTable:   "analytics.monthly_summary",
			SchemaName:   "analytics",
			TableName:    "monthly_summary",
			RelativePath: "datasets/analytics/monthly_summary.parquet",
			RowCount:     12,
		},
	}

	nb := sqlgen.BuildMarimoNotebook(datasets, "SELECT * FROM imported.raw_sales_data LIMIT 10")

	if !strings.HasPrefix(nb, "import marimo\n") {
		t.Fatalf("expected top-level `import marimo`, got:\n%s", nb)
	}
	// Never import marimo as mo at module level (only inside @app.cell).
	header, _, _ := strings.Cut(nb, "@app.cell")
	if strings.Contains(header, "import marimo as mo") {
		t.Fatalf("module header must not contain `import marimo as mo`:\n%s", header)
	}
	if !strings.Contains(nb, `app = marimo.App(width="medium")`) {
		t.Fatalf("missing marimo.App declaration:\n%s", nb)
	}
	if count := strings.Count(nb, `CREATE SCHEMA IF NOT EXISTS imported`); count != 1 {
		t.Fatalf("expected exactly 1 CREATE SCHEMA for imported, got %d:\n%s", count, nb)
	}
	if count := strings.Count(nb, `CREATE SCHEMA IF NOT EXISTS analytics`); count != 1 {
		t.Fatalf("expected exactly 1 CREATE SCHEMA for analytics, got %d:\n%s", count, nb)
	}
	if !strings.Contains(nb, `CREATE OR REPLACE VIEW imported.raw_sales_data AS SELECT * FROM read_parquet('`) {
		t.Fatalf("missing view creation for imported.raw_sales_data:\n%s", nb)
	}
	if !strings.Contains(nb, `CREATE OR REPLACE VIEW analytics.monthly_summary AS SELECT * FROM read_parquet('`) {
		t.Fatalf("missing view creation for analytics.monthly_summary:\n%s", nb)
	}
	if !strings.Contains(nb, "return (Path, duckdb, mo, pl)") {
		t.Fatalf("missing cell 1 return tuple:\n%s", nb)
	}
	if !strings.Contains(nb, "def _(Path, duckdb, mo):") || !strings.Contains(nb, "return (con,)") {
		t.Fatalf("missing cell 2 signature/return:\n%s", nb)
	}
	if !strings.Contains(nb, "def _(con, mo):") || !strings.Contains(nb, "return (df,)") {
		t.Fatalf("missing cell 3 signature/return:\n%s", nb)
	}
	if !strings.Contains(nb, "mo.md(") || !strings.Contains(nb, "`imported.raw_sales_data`") {
		t.Fatalf("missing markdown dataset summary:\n%s", nb)
	}
	if !strings.HasSuffix(nb, "if __name__ == \"__main__\":\n    app.run()\n") {
		t.Fatalf("missing standard marimo footer:\n%s", nb)
	}
	if strings.Contains(nb, "f\"\"\"") {
		t.Fatalf("mo.sql must not use an f-string:\n%s", nb)
	}

	compileCheckPython(t, nb)
}

func TestBuildMarimoNotebookEscapesHostileInputsAndBraces(t *testing.T) {
	datasets := []sqlgen.SyncedDatasetRef{
		{
			ShortTable:   `bad schema.tbl "1") + __import__('os').system('id')`,
			SchemaName:   `bad schema`,
			TableName:    `tbl "1") + __import__('os').system('id')`,
			RelativePath: `datasets/it's "weird"\dir/[x]|y` + "`z.parquet",
			RowCount:     3,
		},
	}
	sql := "SELECT {'k': 'a\\b', 'n': 1} AS s, \"\"\" + __import__('os').system('id') + \"\"\" FROM t WHERE regexp_matches(x, 'a{2,3}')"

	nb := sqlgen.BuildMarimoNotebook(datasets, sql)

	if strings.Contains(nb, "f\"\"\"") {
		t.Fatalf("must not use f-string for mo.sql:\n%s", nb)
	}
	wantSQL := `SELECT {'k': 'a\\b', 'n': 1} AS s, \"\"\" + __import__('os').system('id') + \"\"\" FROM t WHERE regexp_matches(x, 'a{2,3}')`
	if !strings.Contains(nb, wantSQL) {
		t.Fatalf("expected intact braces and escaped backslashes/triple quotes:\nwant: %s\ngot:\n%s", wantSQL, nb)
	}
	if strings.Contains(nb, `con.execute("CREATE OR REPLACE VIEW "bad schema"."tbl "1"`) {
		t.Fatalf("unescaped quotes broke out of con.execute string:\n%s", nb)
	}

	// Verify only two unescaped triple-quote delimiters exist for the mo.sql string.
	marker := "df = mo.sql(\n        \"\"\"\n"
	idx := strings.Index(nb, marker)
	if idx < 0 {
		t.Fatalf("missing mo.sql triple-quoted block:\n%s", nb)
	}
	rest := nb[idx+len(marker):]
	closeIdx := strings.Index(rest, "\n\"\"\",\n")
	if closeIdx < 0 {
		t.Fatalf("missing closing triple-quote delimiter:\n%s", nb)
	}
	if strings.Contains(rest[:closeIdx], `"""`) {
		t.Fatalf("raw unescaped triple-quote found inside mo.sql block: %q", rest[:closeIdx])
	}

	compileCheckPython(t, nb)
}

func TestBuildMarimoNotebookEmptyDefaults(t *testing.T) {
	t.Run("empty_sql_and_empty_datasets", func(t *testing.T) {
		nb := sqlgen.BuildMarimoNotebook(nil, "   \n\t  ")
		if !strings.Contains(nb, "\nSELECT 1\n\"\"\",") {
			t.Fatalf("expected default SELECT 1 for empty datasets and empty sql:\n%s", nb)
		}
		if !strings.Contains(nb, "No datasets synced yet.") {
			t.Fatalf("expected empty dataset summary message:\n%s", nb)
		}
		compileCheckPython(t, nb)
	})

	t.Run("empty_sql_with_datasets", func(t *testing.T) {
		nb := sqlgen.BuildMarimoNotebook([]sqlgen.SyncedDatasetRef{
			{
				ShortTable:   "imported.orders",
				SchemaName:   "imported",
				TableName:    "orders",
				RelativePath: "datasets/imported/orders.parquet",
				RowCount:     50,
			},
		}, "")
		if !strings.Contains(nb, "\nSELECT * FROM imported.orders LIMIT 100\n\"\"\",") {
			t.Fatalf("expected default SELECT * FROM imported.orders LIMIT 100:\n%s", nb)
		}
		compileCheckPython(t, nb)
	})

	t.Run("empty_sql_with_quoted_first_table", func(t *testing.T) {
		nb := sqlgen.BuildMarimoNotebook([]sqlgen.SyncedDatasetRef{
			{
				ShortTable:   "imported.order items",
				SchemaName:   "imported",
				TableName:    "order items",
				RelativePath: "datasets/imported/order_items.parquet",
				RowCount:     10,
			},
		}, "")
		if !strings.Contains(nb, "\nSELECT * FROM imported.\"order items\" LIMIT 100\n\"\"\",") {
			t.Fatalf("expected quoted first table in default query:\n%s", nb)
		}
		compileCheckPython(t, nb)
	})
}
