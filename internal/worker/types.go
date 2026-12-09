package worker

import "fmt"

// Column describes one column in a DuckDB table.
type Column struct {
	Name string `json:"name"`
	Type string `json:"type"`
}

// Dataset represents a registered table in the active DuckDB session.
type Dataset struct {
	ID         string   `json:"id"`
	Name       string   `json:"name"`
	SourceType string   `json:"source_type"`
	Table      string   `json:"table"`
	ShortTable string   `json:"short_table"`
	Columns    []Column `json:"columns"`
	RowCount   int      `json:"row_count"`
	Sheet      *string  `json:"sheet,omitempty"`
	SchemaName string   `json:"schema_name"`
}

// HealthInfo is returned by GET /health.
type HealthInfo struct {
	Status           string `json:"status"`
	DatagruntVersion string `json:"datagrunt_version"`
}

// StagedFile holds preview data for an uploaded file awaiting confirmation.
type StagedFile struct {
	StagedID          string     `json:"staged_id"`
	Filename          string     `json:"filename"`
	SourceType        string     `json:"source_type"`
	Sheets            []string   `json:"sheets,omitempty"`
	Columns           []string   `json:"columns"`
	ColumnsNormalized []string   `json:"columns_normalized"`
	Rows              [][]string `json:"rows"`
}

// StagedPreview holds re-previewed columns and sample rows for a staged file.
type StagedPreview struct {
	Columns           []string   `json:"columns"`
	ColumnsNormalized []string   `json:"columns_normalized"`
	Rows              [][]string `json:"rows"`
}

// StagedPreviewRequest customizes preview read options for a staged file.
type StagedPreviewRequest struct {
	Sheet     *string `json:"sheet,omitempty"`
	SkipRows  int     `json:"skip_rows"`
	HasHeader bool    `json:"has_header"`
}

// ConfirmItem configures how one staged file is ingested into DuckDB.
type ConfirmItem struct {
	StagedID         string   `json:"staged_id"`
	Filename         string   `json:"filename"`
	Sheets           []string `json:"sheets,omitempty"`
	NormalizeColumns bool     `json:"normalize_columns"`
	ForceText        bool     `json:"force_text"`
	SchemaName       string   `json:"schema_name"`
	SkipRows         int      `json:"skip_rows"`
	HasHeader        bool     `json:"has_header"`
}

// ConfirmResponse returns updated datasets and newly imported IDs.
type ConfirmResponse struct {
	Datasets    []Dataset `json:"datasets"`
	ImportedIDs []string  `json:"imported_ids"`
}

// CastRequest changes a column's DuckDB type in place.
type CastRequest struct {
	Column  string `json:"column"`
	Type    string `json:"type"`
	Lenient bool   `json:"lenient"`
}

// CastResponse reports cast success or failing row diagnostics.
type CastResponse struct {
	OK           bool      `json:"ok"`
	FailingCount int       `json:"failing_count"`
	Example      *string   `json:"example,omitempty"`
	NulledCount  int       `json:"nulled_count"`
	Dataset      *Dataset  `json:"dataset,omitempty"`
	Datasets     []Dataset `json:"datasets"`
}

// QueryRequest executes one or more SQL statements in DuckDB.
type QueryRequest struct {
	SQL           string  `json:"sql"`
	Limit         int     `json:"limit"`
	MaterializeAs *string `json:"materialize_as,omitempty"`
}

// QueryStatement holds the result of a single executed SQL statement.
type QueryStatement struct {
	Statement    string   `json:"statement"`
	Columns      []string `json:"columns"`
	ColumnTypes  []string `json:"column_types"`
	Rows         [][]any  `json:"rows"`
	Truncated    bool     `json:"truncated"`
	HasResultSet bool     `json:"has_result_set"`
	Error        *string  `json:"error,omitempty"`
	Detail       *string  `json:"detail,omitempty"`
}

// QueryResponse is returned by POST /query.
type QueryResponse struct {
	DurationMS   float64          `json:"duration_ms"`
	Statements   []QueryStatement `json:"statements"`
	Materialized *Dataset         `json:"materialized,omitempty"`
	Datasets     []Dataset        `json:"datasets"`
}

// PageRequest fetches a paginated, searched, sorted window of a SQL query.
type PageRequest struct {
	SQL           string  `json:"sql"`
	Offset        int     `json:"offset"`
	Limit         int     `json:"limit"`
	Search        *string `json:"search,omitempty"`
	SortColumn    *string `json:"sort_column,omitempty"`
	SortDirection string  `json:"sort_direction"`
}

// PageResponse is returned by POST /page.
type PageResponse struct {
	Columns     []string `json:"columns"`
	ColumnTypes []string `json:"column_types"`
	Rows        [][]any  `json:"rows"`
	Total       int      `json:"total"`
	Offset      int      `json:"offset"`
	Limit       int      `json:"limit"`
	DurationMS  float64  `json:"duration_ms"`
}

// ExportRequest exports a query or dataset to CSV, Parquet, or JSON.
type ExportRequest struct {
	SQL       *string `json:"sql,omitempty"`
	DatasetID *string `json:"dataset_id,omitempty"`
	Format    string  `json:"format"`
	Filename  string  `json:"filename"`
}

// APIError captures a structured HTTP error returned by the worker.
type APIError struct {
	StatusCode int
	Detail     string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("worker error (%d): %s", e.StatusCode, e.Detail)
}
