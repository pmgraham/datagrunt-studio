package ui

import (
	"encoding/json"
	"strings"

	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

// SchemaColumn is one column entry exposed to SQL editor autocomplete.
type SchemaColumn struct {
	Name string `json:"name"`
	Type string `json:"type"`
}

// SchemaTable is one dataset table exposed to SQL editor autocomplete.
type SchemaTable struct {
	ShortTable string         `json:"short_table"`
	TableName  string         `json:"table_name"`
	Schema     string         `json:"schema"`
	Columns    []SchemaColumn `json:"columns"`
}

// SchemaCatalog is the JSON payload powering live SQL autocomplete.
type SchemaCatalog struct {
	Tables []SchemaTable `json:"tables"`
}

// BuildSchemaCatalog builds the autocomplete catalog from active session datasets.
func BuildSchemaCatalog(datasets []worker.Dataset) SchemaCatalog {
	tables := make([]SchemaTable, 0, len(datasets))
	for _, ds := range datasets {
		tableName := ds.ShortTable
		if idx := strings.LastIndex(ds.ShortTable, "."); idx >= 0 {
			tableName = ds.ShortTable[idx+1:]
		}
		cols := make([]SchemaColumn, 0, len(ds.Columns))
		for _, c := range ds.Columns {
			cols = append(cols, SchemaColumn{Name: c.Name, Type: c.Type})
		}
		tables = append(tables, SchemaTable{
			ShortTable: ds.ShortTable,
			TableName:  tableName,
			Schema:     ds.SchemaName,
			Columns:    cols,
		})
	}
	return SchemaCatalog{Tables: tables}
}

func colTypeAt(types []string, idx int) string {
	if idx >= 0 && idx < len(types) {
		return types[idx]
	}
	return ""
}

func nextSortDir(activeCol, targetCol, currentDir string) string {
	if activeCol == targetCol && currentDir == "asc" {
		return "desc"
	}
	return "asc"
}

// MarshalJSON encodes v as compact JSON, falling back to "{}" on error.
func MarshalJSON(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		return "{}"
	}
	return string(b)
}

func pageVals(sql string, offset, limit int, search, sortCol, sortDir string) string {
	payload := map[string]any{
		"sql":            sql,
		"offset":         offset,
		"limit":          limit,
		"search":         search,
		"sort_column":    sortCol,
		"sort_direction": sortDir,
	}
	return MarshalJSON(payload)
}

// SelectPreviewColumns returns normalized column names when normalize is enabled
// and normalized names are available; otherwise it returns the original names.
func SelectPreviewColumns(columns, normalized []string, normalize bool) []string {
	if normalize && len(normalized) > 0 {
		return normalized
	}
	return columns
}
