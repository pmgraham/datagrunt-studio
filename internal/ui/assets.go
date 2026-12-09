package ui

import (
	"embed"
	"fmt"
	"io/fs"
	"sort"
	"strings"

	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

//go:embed static/app.css static/htmx.min.js static/app.js
var embeddedStatic embed.FS

// StaticFS returns the embedded static filesystem rooted at static/.
func StaticFS() fs.FS {
	sub, err := fs.Sub(embeddedStatic, "static")
	if err != nil {
		panic(err)
	}
	return sub
}

// SchemaGroup groups datasets under a schema heading for the sidebar rail.
type SchemaGroup struct {
	Name     string
	Datasets []worker.Dataset
}

// GroupBySchema organizes datasets into deterministic schema sections.
func GroupBySchema(datasets []worker.Dataset) []SchemaGroup {
	bySchema := make(map[string][]worker.Dataset)
	for _, ds := range datasets {
		s := ds.SchemaName
		if s == "" {
			s = "imported"
		}
		bySchema[s] = append(bySchema[s], ds)
	}

	keys := make([]string, 0, len(bySchema))
	for k := range bySchema {
		keys = append(keys, k)
	}
	priority := map[string]int{"imported": 0, "transformed": 1, "main": 2}
	sort.Slice(keys, func(i, j int) bool {
		pi, okI := priority[keys[i]]
		pj, okJ := priority[keys[j]]
		if okI && okJ && pi != pj {
			return pi < pj
		}
		if okI != okJ {
			return okI
		}
		return keys[i] < keys[j]
	})

	groups := make([]SchemaGroup, 0, len(keys))
	for _, k := range keys {
		groups = append(groups, SchemaGroup{Name: k, Datasets: bySchema[k]})
	}
	return groups
}

// SourceBadge returns a short uppercase tag for a dataset source type.
func SourceBadge(sourceType string) string {
	switch strings.ToLower(sourceType) {
	case "excel":
		return "XLSX"
	case "parquet":
		return "PARQ"
	case "tsv":
		return "TSV"
	case "query", "sql":
		return "SQL"
	default:
		return "CSV"
	}
}

// IsNumericType reports whether a DuckDB type should render right-aligned.
func IsNumericType(duckType string) bool {
	u := strings.ToUpper(duckType)
	return strings.Contains(u, "INT") ||
		strings.Contains(u, "DOUBLE") ||
		strings.Contains(u, "FLOAT") ||
		strings.Contains(u, "DECIMAL") ||
		strings.Contains(u, "NUMERIC") ||
		strings.Contains(u, "REAL")
}

// TypePillClass returns the semantic pill class for a DuckDB column type.
func TypePillClass(duckType string) string {
	u := strings.ToUpper(duckType)
	switch {
	case IsNumericType(u):
		return "type-pill type-pill-num"
	case strings.Contains(u, "DATE") || strings.Contains(u, "TIME"):
		return "type-pill type-pill-date"
	case strings.Contains(u, "BOOL"):
		return "type-pill type-pill-bool"
	default:
		return "type-pill"
	}
}

// ShortType abbreviates verbose DuckDB type names for tight column headers.
func ShortType(duckType string) string {
	u := strings.ToUpper(duckType)
	switch u {
	case "VARCHAR":
		return "TEXT"
	case "INTEGER":
		return "INT"
	case "BIGINT":
		return "INT64"
	case "DOUBLE":
		return "FLOAT"
	case "BOOLEAN":
		return "BOOL"
	case "TIMESTAMP":
		return "TS"
	default:
		if len(u) > 10 {
			return u[:10]
		}
		return u
	}
}

// FormatCell renders a JSON-decoded cell value safely for display.
func FormatCell(val any) (string, bool) {
	if val == nil {
		return "NULL", true
	}
	switch v := val.(type) {
	case string:
		return v, false
	case bool:
		if v {
			return "true", false
		}
		return "false", false
	case float64:
		if v == float64(int64(v)) {
			return fmt.Sprintf("%d", int64(v)), false
		}
		return fmt.Sprintf("%g", v), false
	default:
		return fmt.Sprintf("%v", v), false
	}
}

// FormatCount formats integer counts cleanly with comma separators.
func FormatCount(n int) string {
	s := fmt.Sprintf("%d", n)
	if len(s) <= 3 {
		return s
	}
	var out strings.Builder
	rem := len(s) % 3
	if rem > 0 {
		out.WriteString(s[:rem])
		if len(s) > rem {
			out.WriteByte(',')
		}
	}
	for i := rem; i < len(s); i += 3 {
		if i > rem {
			out.WriteByte(',')
		}
		out.WriteString(s[i : i+3])
	}
	return out.String()
}

// WorkbenchVM holds state for rendering the tabbed workbench panel.
type WorkbenchVM struct {
	ActiveTab    string // sql, clean, join, python
	SQL          string
	Datasets     []worker.Dataset
	SelectedID   string
	CleanTable   string
	JoinLeft     string
	JoinRight    string
	PythonCode   string
	CastTypes    []string
}

// ResultsVM holds state for rendering the results grid and pagination toolbar.
type ResultsVM struct {
	SQL           string
	Columns       []string
	ColumnTypes   []string
	Rows          [][]any
	Total         int
	Offset        int
	Limit         int
	Search        string
	SortColumn    string
	SortDirection string
	DurationMS    float64
	ErrorMessage  string
	StatusMessage string
	HasResultSet  bool
	ExportName    string
}

// PageVM is the top-level view model for the Studio workspace page.
type PageVM struct {
	DatagruntVersion string
	Datasets         []worker.Dataset
	ActiveDatasetID  string
	Workbench        WorkbenchVM
	Results          ResultsVM
}
