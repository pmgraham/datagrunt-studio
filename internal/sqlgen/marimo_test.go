package sqlgen_test

import (
	"encoding/json"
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

func findMarimoPython(t *testing.T) string {
	t.Helper()
	candidates := []string{}
	venvPy := filepath.Join("..", "..", "worker", ".venv", "bin", "python")
	if abs, err := filepath.Abs(venvPy); err == nil {
		if info, err := os.Stat(abs); err == nil && !info.IsDir() {
			candidates = append(candidates, abs)
		}
	}
	if sysPy, err := exec.LookPath("python3"); err == nil {
		candidates = append(candidates, sysPy)
	}
	for _, py := range candidates {
		cmd := exec.Command(py, "-c", "import duckdb, marimo")
		if err := cmd.Run(); err == nil {
			return py
		}
	}
	t.Skipf("no python interpreter with duckdb and marimo available (checked %v)", candidates)
	return ""
}

func TestBuildMarimoNotebookStructureAndMultipleSchemas(t *testing.T) {
	datasets := []sqlgen.SyncedDatasetRef{
		{
			ShortTable:   "imported.raw_sales_data",
			SchemaName:   "imported",
			TableName:    "raw_sales_data",
			RelativePath: "_studio_data/imported/raw_sales_data.parquet",
			RowCount:     120,
		},
		{
			ShortTable:   "imported.region_master",
			SchemaName:   "imported",
			TableName:    "region_master",
			RelativePath: "_studio_data/imported/region_master.parquet",
			RowCount:     5,
		},
		{
			ShortTable:   "analytics.monthly_summary",
			SchemaName:   "analytics",
			TableName:    "monthly_summary",
			RelativePath: "_studio_data/analytics/monthly_summary.parquet",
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
	if !strings.Contains(nb, "mo.watch.file") {
		t.Fatalf("expected Cell 1 to watch manifest via mo.watch.file:\n%s", nb)
	}
	if !strings.Contains(nb, "_studio_data") || !strings.Contains(nb, "manifest.json") {
		t.Fatalf("expected notebook to reference _studio_data and manifest.json:\n%s", nb)
	}
	if strings.Contains(nb, "CREATE OR REPLACE VIEW imported.raw_sales_data") {
		t.Fatalf("notebook must not hardcode static view for imported.raw_sales_data:\n%s", nb)
	}
	if strings.Contains(nb, "CREATE OR REPLACE VIEW analytics.monthly_summary") {
		t.Fatalf("notebook must not hardcode static view for analytics.monthly_summary:\n%s", nb)
	}
	if strings.Contains(nb, "CREATE SCHEMA IF NOT EXISTS imported") || strings.Contains(nb, "CREATE SCHEMA IF NOT EXISTS analytics") {
		t.Fatalf("notebook must not hardcode static CREATE SCHEMA statements:\n%s", nb)
	}
	if !strings.Contains(nb, "return (Path, duckdb, json, mo, pl, studio_manifest)") {
		t.Fatalf("missing cell 1 return tuple:\n%s", nb)
	}
	if !strings.Contains(nb, "@app.cell\ndef _():") {
		t.Fatalf("expected cell 1 with bare @app.cell decorator:\n%s", nb)
	}
	if strings.Contains(nb, "disabled=True") {
		t.Fatalf("notebook must not contain disabled=True:\n%s", nb)
	}
	cell2Marker := "@app.cell(hide_code=True)\ndef studio_protected_setup(Path, duckdb, json, mo, studio_manifest):"
	cell2Start := strings.Index(nb, cell2Marker)
	if cell2Start < 0 || !strings.Contains(nb, "return (con,)") {
		t.Fatalf("missing cell 2 signature/return:\n%s", nb)
	}
	cell2Rest := nb[cell2Start:]
	nextCellOffset := strings.Index(cell2Rest[len(cell2Marker):], "@app.cell")
	if nextCellOffset < 0 {
		t.Fatalf("missing cell 3 after cell 2:\n%s", nb)
	}
	cell2 := cell2Rest[:len(cell2Marker)+nextCellOffset]
	for _, want := range []string{
		"Protected Studio setup cell",
		"mo.callout(",
		`kind="neutral"`,
		`title="Protected · Studio Dataset Bridge"`,
		"Show code",
		"con = duckdb.default_connection()",
	} {
		if !strings.Contains(cell2, want) {
			t.Fatalf("expected cell 2 to contain %q:\n%s", want, cell2)
		}
	}
	if strings.Contains(cell2, "con = duckdb.connect()") {
		t.Fatalf("cell 2 must not contain `con = duckdb.connect()`:\n%s", cell2)
	}
	if !strings.Contains(nb, "_manifest_path = Path(studio_manifest())") {
		t.Fatalf("missing manifest path resolution in cell 2:\n%s", nb)
	}
	if !strings.Contains(nb, "@app.cell\ndef _(con, mo):") || !strings.Contains(nb, "return (df,)") {
		t.Fatalf("missing cell 3 signature/return:\n%s", nb)
	}
	if !strings.Contains(nb, "mo.md(") || !strings.Contains(nb, "### Available datasets") || !strings.Contains(nb, "No datasets synced yet.") {
		t.Fatalf("missing dynamic markdown dataset summary / empty fallback:\n%s", nb)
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

func TestBuildMarimoNotebookRuntimeDynamicManifest(t *testing.T) {
	pyBin := findMarimoPython(t)

	initial := []sqlgen.SyncedDatasetRef{
		{
			ShortTable:   "imported.initial_tbl",
			SchemaName:   "imported",
			TableName:    "initial_tbl",
			RelativePath: "_studio_data/imported/initial_tbl.parquet",
			RowCount:     1,
		},
	}
	// Pass SELECT 1 so Cell 3 runs cleanly even though initial_tbl does not exist on disk.
	nb := sqlgen.BuildMarimoNotebook(initial, "SELECT 1")

	t.Run("loads_added_hostile_and_blocks_traversal_and_passes_marimo_check", func(t *testing.T) {
		root := t.TempDir()
		nbDir := filepath.Join(root, "a", "notebooks")
		dataDir := filepath.Join(nbDir, "_studio_data")
		if err := os.MkdirAll(dataDir, 0o700); err != nil {
			t.Fatalf("mkdir dataDir: %v", err)
		}

		nbPath := filepath.Join(nbDir, "nb.py")
		if err := os.WriteFile(nbPath, []byte(nb), 0o600); err != nil {
			t.Fatalf("write notebook: %v", err)
		}

		// Create real Parquet files AFTER notebook generation, including one outside _studio_data/.
		setupPy := `
import sys
from pathlib import Path
import duckdb

root = Path(sys.argv[1])
data_dir = root / "a" / "notebooks" / "_studio_data"

def write_pq(path: Path, sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    escaped = path.as_posix().replace("'", "''")
    con.execute(f"COPY ({sql}) TO '{escaped}' (FORMAT PARQUET)")
    con.close()

write_pq(data_dir / "imported" / "added_after.parquet", "SELECT 1 AS id, 'alpha' AS label UNION ALL SELECT 2, 'beta'")
write_pq(data_dir / "analytics" / "second_schema_tbl.parquet", "SELECT 42 AS metric")
write_pq(data_dir / "odd'schema" / "tbl_1.parquet", "SELECT 7 AS id, 'quoted' AS label")
write_pq(root / "escape.parquet", "SELECT 999 AS secret")
`
		if out, err := exec.Command(pyBin, "-c", setupPy, root).CombinedOutput(); err != nil {
			t.Fatalf("create parquet fixtures failed: %v\noutput:\n%s", err, string(out))
		}

		manifest := map[string]any{
			"datasets": []map[string]any{
				{
					"short_table":   "imported.added_after",
					"schema_name":   "imported",
					"table_name":    "added_after",
					"relative_path": "_studio_data/imported/added_after.parquet",
					"row_count":     2,
				},
				{
					"short_table":   "analytics.second_schema_tbl",
					"schema_name":   "analytics",
					"table_name":    "second_schema_tbl",
					"relative_path": "_studio_data/analytics/second_schema_tbl.parquet",
					"row_count":     1,
				},
				{
					"short_table":   `odd schema.tbl "1"`,
					"schema_name":   "odd schema",
					"table_name":    `tbl "1"`,
					"relative_path": "_studio_data/odd'schema/tbl_1.parquet",
					"row_count":     1,
				},
				{
					"short_table":   "imported.escaped_tbl",
					"schema_name":   "imported",
					"table_name":    "escaped_tbl",
					"relative_path": "../../escape.parquet",
					"row_count":     1,
				},
			},
		}
		rawManifest, err := json.MarshalIndent(manifest, "", "  ")
		if err != nil {
			t.Fatalf("marshal manifest: %v", err)
		}
		if err := os.WriteFile(filepath.Join(dataDir, "manifest.json"), rawManifest, 0o600); err != nil {
			t.Fatalf("write manifest: %v", err)
		}

		verifyPy := `
import importlib.util
import sys
import marimo as mo

nb_path = sys.argv[1]
spec = importlib.util.spec_from_file_location("studio_nb", nb_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
outputs, defs = mod.app.run()
con = defs["con"]

cell_data = list(mod.app._cell_manager.cell_data())
setup_cells = [cd for cd in cell_data if cd.name == "studio_protected_setup"]
assert len(setup_cells) == 1, f"expected studio_protected_setup cell, got: {[cd.name for cd in cell_data]!r}"
setup_cd = setup_cells[0]
assert setup_cd.config.hide_code is True, f"expected hide_code=True, got: {setup_cd.config!r}"
assert setup_cd.config.disabled is False, f"expected disabled=False, got: {setup_cd.config!r}"

assert any(
    "Protected · Studio Dataset Bridge" in getattr(o, "text", str(o))
    for o in outputs
), f"missing Protected · Studio Dataset Bridge callout in outputs: {outputs!r}"

rows1 = con.execute("SELECT id, label FROM imported.added_after ORDER BY id").fetchall()
assert rows1 == [(1, "alpha"), (2, "beta")], f"unexpected added_after rows: {rows1!r}"

rows2 = con.execute("SELECT metric FROM analytics.second_schema_tbl").fetchall()
assert rows2 == [(42,)], f"unexpected second_schema_tbl rows: {rows2!r}"

rows3 = con.execute('SELECT id, label FROM "odd schema"."tbl ""1"""').fetchall()
assert rows3 == [(7, "quoted")], f"unexpected hostile table rows: {rows3!r}"

rows_default = mo.sql("SELECT COUNT(*) AS n FROM imported.added_after")
assert rows_default.to_dicts() == [{"n": 2}], f"unexpected mo.sql count without engine=: {rows_default!r}"

try:
    bad = con.execute("SELECT * FROM imported.escaped_tbl").fetchall()
except Exception:
    pass
else:
    raise AssertionError(f"path traversal entry was mounted as a view: {bad!r}")
`
		if out, err := exec.Command(pyBin, "-c", verifyPy, nbPath).CombinedOutput(); err != nil {
			t.Fatalf("notebook runtime verification failed: %v\noutput:\n%s\nsource:\n%s", err, string(out), nb)
		}

		checkOut, checkErr := exec.Command(pyBin, "-m", "marimo", "check", nbPath).CombinedOutput()
		if len(checkOut) > 0 {
			t.Logf("marimo check output:\n%s", string(checkOut))
		}
		if checkErr != nil {
			t.Fatalf("marimo check failed: %v\noutput:\n%s", checkErr, string(checkOut))
		}
	})

	t.Run("drops_stale_studio_views_and_preserves_user_views", func(t *testing.T) {
		nbDir := t.TempDir()
		dataDir := filepath.Join(nbDir, "_studio_data")
		if err := os.MkdirAll(dataDir, 0o700); err != nil {
			t.Fatalf("mkdir dataDir: %v", err)
		}

		nbPath := filepath.Join(nbDir, "nb.py")
		if err := os.WriteFile(nbPath, []byte(nb), 0o600); err != nil {
			t.Fatalf("write notebook: %v", err)
		}

		setupPy := `
import sys
from pathlib import Path
import duckdb

data_dir = Path(sys.argv[1])

def write_pq(path: Path, sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    escaped = path.as_posix().replace("'", "''")
    con.execute(f"COPY ({sql}) TO '{escaped}' (FORMAT PARQUET)")
    con.close()

write_pq(data_dir / "imported" / "keep_tbl.parquet", "SELECT 1 AS id, 'stay' AS label UNION ALL SELECT 2, 'kept'")
write_pq(data_dir / "imported" / "drop_tbl.parquet", "SELECT 10 AS id, 'gone' AS label")
`
		if out, err := exec.Command(pyBin, "-c", setupPy, dataDir).CombinedOutput(); err != nil {
			t.Fatalf("create parquet fixtures failed: %v\noutput:\n%s", err, string(out))
		}

		manifest := map[string]any{
			"datasets": []map[string]any{
				{
					"short_table":   "imported.keep_tbl",
					"schema_name":   "imported",
					"table_name":    "keep_tbl",
					"relative_path": "_studio_data/imported/keep_tbl.parquet",
					"row_count":     2,
				},
				{
					"short_table":   "imported.drop_tbl",
					"schema_name":   "imported",
					"table_name":    "drop_tbl",
					"relative_path": "_studio_data/imported/drop_tbl.parquet",
					"row_count":     1,
				},
			},
		}
		rawManifest, err := json.MarshalIndent(manifest, "", "  ")
		if err != nil {
			t.Fatalf("marshal manifest: %v", err)
		}
		manifestPath := filepath.Join(dataDir, "manifest.json")
		if err := os.WriteFile(manifestPath, rawManifest, 0o600); err != nil {
			t.Fatalf("write manifest: %v", err)
		}

		verifyPy := `
import importlib.util
import json
import sys
from pathlib import Path
import duckdb
import marimo as mo

nb_path = Path(sys.argv[1])
manifest_path = Path(sys.argv[2])

spec = importlib.util.spec_from_file_location("studio_nb_stale", nb_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# 1. Load and execute app.run() on nb.py.
mod.app.run()

# 2. Create a user-defined view on duckdb.default_connection() that does not reference _studio_data/.
duckdb.default_connection().execute(
    "CREATE OR REPLACE VIEW main.user_keep AS SELECT 42 AS answer"
)

# 3. Confirm imported.keep_tbl, imported.drop_tbl, and main.user_keep return expected results via mo.sql without engine=.
keep_before = mo.sql("SELECT id, label FROM imported.keep_tbl ORDER BY id")
assert keep_before.to_dicts() == [
    {"id": 1, "label": "stay"},
    {"id": 2, "label": "kept"},
], f"unexpected keep_tbl rows before refresh: {keep_before!r}"

drop_before = mo.sql("SELECT id, label FROM imported.drop_tbl ORDER BY id")
assert drop_before.to_dicts() == [
    {"id": 10, "label": "gone"},
], f"unexpected drop_tbl rows before refresh: {drop_before!r}"

user_before = mo.sql("SELECT answer FROM main.user_keep")
assert user_before.to_dicts() == [{"answer": 42}], f"unexpected user_keep before refresh: {user_before!r}"

# 4. Rewrite manifest.json to contain ONLY imported.keep_tbl.
updated_manifest = {
    "datasets": [
        {
            "short_table": "imported.keep_tbl",
            "schema_name": "imported",
            "table_name": "keep_tbl",
            "relative_path": "_studio_data/imported/keep_tbl.parquet",
            "row_count": 2,
        }
    ]
}
manifest_path.write_text(json.dumps(updated_manifest, indent=2), encoding="utf-8")

# 5. Re-execute app.run() in the same Python process (reusing duckdb.default_connection()).
mod.app.run()

# 6. Assert keep_tbl and user_keep remain, and drop_tbl raises an exception.
keep_after = mo.sql("SELECT id, label FROM imported.keep_tbl ORDER BY id")
assert keep_after.to_dicts() == [
    {"id": 1, "label": "stay"},
    {"id": 2, "label": "kept"},
], f"unexpected keep_tbl rows after refresh: {keep_after!r}"

user_after = mo.sql("SELECT answer FROM main.user_keep")
assert user_after.to_dicts() == [{"answer": 42}], f"unexpected user_keep after refresh: {user_after!r}"

try:
    stale = mo.sql("SELECT * FROM imported.drop_tbl")
except Exception:
    pass
else:
    raise AssertionError(f"stale studio view imported.drop_tbl was not dropped: {stale!r}")
`
		if out, err := exec.Command(pyBin, "-c", verifyPy, nbPath, manifestPath).CombinedOutput(); err != nil {
			t.Fatalf("stale view runtime verification failed: %v\noutput:\n%s\nsource:\n%s", err, string(out), nb)
		}
	})

	t.Run("missing_manifest_degrades_gracefully", func(t *testing.T) {
		nbDir := t.TempDir()
		nbPath := filepath.Join(nbDir, "nb.py")
		if err := os.WriteFile(nbPath, []byte(nb), 0o600); err != nil {
			t.Fatalf("write notebook: %v", err)
		}

		verifyPy := `
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("studio_nb_missing", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
outputs, defs = mod.app.run()
con = defs["con"]
assert con.execute("SELECT 1").fetchall() == [(1,)]
`
		if out, err := exec.Command(pyBin, "-c", verifyPy, nbPath).CombinedOutput(); err != nil {
			t.Fatalf("missing manifest runtime failed: %v\noutput:\n%s\nsource:\n%s", err, string(out), nb)
		}
	})

	t.Run("corrupt_manifest_degrades_gracefully", func(t *testing.T) {
		nbDir := t.TempDir()
		dataDir := filepath.Join(nbDir, "_studio_data")
		if err := os.MkdirAll(dataDir, 0o700); err != nil {
			t.Fatalf("mkdir dataDir: %v", err)
		}
		if err := os.WriteFile(filepath.Join(dataDir, "manifest.json"), []byte("{not valid json"), 0o600); err != nil {
			t.Fatalf("write corrupt manifest: %v", err)
		}
		nbPath := filepath.Join(nbDir, "nb.py")
		if err := os.WriteFile(nbPath, []byte(nb), 0o600); err != nil {
			t.Fatalf("write notebook: %v", err)
		}

		verifyPy := `
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("studio_nb_corrupt", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
outputs, defs = mod.app.run()
con = defs["con"]
assert con.execute("SELECT 1").fetchall() == [(1,)]
`
		if out, err := exec.Command(pyBin, "-c", verifyPy, nbPath).CombinedOutput(); err != nil {
			t.Fatalf("corrupt manifest runtime failed: %v\noutput:\n%s\nsource:\n%s", err, string(out), nb)
		}
	})
}
