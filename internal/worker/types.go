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

// PDFDocumentListItem summarizes one extracted PDF stored in the worker session.
type PDFDocumentListItem struct {
	DocID              string `json:"doc_id"`
	Filename           string `json:"filename"`
	PageCount          int    `json:"page_count"`
	ElementCount       int    `json:"element_count"`
	TableCount         int    `json:"table_count"`
	FigureCount        int    `json:"figure_count"`
	HiddenElementCount int    `json:"hidden_element_count"`
	OCR                string `json:"ocr"`
	DPI                int    `json:"dpi"`
	ElementsTable      string `json:"elements_table"`
	ElementsDatasetID  string `json:"elements_dataset_id"`
	HasRationalization bool   `json:"has_rationalization"`
}

// PDFPageSummary describes one extracted page and its quality/route signals.
type PDFPageSummary struct {
	PageNumber       int      `json:"page_number"`
	WidthPt          float64  `json:"width_pt"`
	HeightPt         float64  `json:"height_pt"`
	Status           string   `json:"status"`
	Route            string   `json:"route"`
	ElementCount     int      `json:"element_count"`
	HiddenCount      int      `json:"hidden_count"`
	HasPreview       bool     `json:"has_preview"`
	Warnings         []string `json:"warnings"`
	ImageOnlyReasons []string `json:"image_only_reasons"`
	Error            *string  `json:"error,omitempty"`
}

// PDFTableSummary holds one extracted table preview from a PDF document.
type PDFTableSummary struct {
	Index            int        `json:"index"`
	ElementID        string     `json:"element_id"`
	PageNumber       int        `json:"page_number"`
	ExtractionMethod string     `json:"extraction_method"`
	Headers          []string   `json:"headers"`
	Rows             [][]string `json:"rows"`
	RowCount         int        `json:"row_count"`
	ColCount         int        `json:"col_count"`
	Truncated        bool       `json:"truncated"`
}

// PDFFigureSummary holds metadata for one extracted figure image.
type PDFFigureSummary struct {
	Index      int    `json:"index"`
	ElementID  string `json:"element_id"`
	PageNumber int    `json:"page_number"`
	WidthPx    int    `json:"width_px"`
	HeightPx   int    `json:"height_px"`
	Caption    string `json:"caption"`
	Filename   string `json:"filename"`
}

// PDFElementSummary holds one structured document element preview.
type PDFElementSummary struct {
	ElementID     string   `json:"element_id"`
	Type          string   `json:"type"`
	PageNumber    int      `json:"page_number"`
	ReadingOrder  int      `json:"reading_order"`
	ScopePath     []string `json:"scope_path"`
	Text          string   `json:"text"`
	HiddenReasons []string `json:"hidden_reasons"`
}

// PDFDocumentDetail holds the full inspection payload for one extracted PDF.
type PDFDocumentDetail struct {
	DocID              string              `json:"doc_id"`
	Filename           string              `json:"filename"`
	Title              string              `json:"title"`
	Author             string              `json:"author"`
	SHA256             string              `json:"sha256"`
	OCR                string              `json:"ocr"`
	DPI                int                 `json:"dpi"`
	PageCount          int                 `json:"page_count"`
	ElementCount       int                 `json:"element_count"`
	TableCount         int                 `json:"table_count"`
	FigureCount        int                 `json:"figure_count"`
	HiddenElementCount int                 `json:"hidden_element_count"`
	DegradedPageCount  int                 `json:"degraded_page_count"`
	ElementsTable      string              `json:"elements_table"`
	ElementsDatasetID  string              `json:"elements_dataset_id"`
	Pages              []PDFPageSummary    `json:"pages"`
	Tables             []PDFTableSummary   `json:"tables"`
	Figures            []PDFFigureSummary  `json:"figures"`
	Elements           []PDFElementSummary `json:"elements"`
	ElementsTruncated  bool                `json:"elements_truncated"`
	Markdown           string              `json:"markdown"`
	JSONText           string              `json:"json_text"`
	JSONTruncated      bool                `json:"json_truncated"`
	LastRationalize    *RationalizeResult  `json:"last_rationalization,omitempty"`
}

// PDFListResponse is returned by GET /pdf.
type PDFListResponse struct {
	Documents []PDFDocumentListItem `json:"documents"`
	Providers map[string]bool       `json:"providers"`
}

// PDFDetailResponse is returned by GET /pdf/{id}.
type PDFDetailResponse struct {
	Document  PDFDocumentDetail     `json:"document"`
	Documents []PDFDocumentListItem `json:"documents"`
	Providers map[string]bool       `json:"providers"`
}

// PDFExtractOptions configures PDF extraction parameters.
type PDFExtractOptions struct {
	OCR      string
	DPI      int
	Password string
}

// PDFExtractResponse is returned by POST /pdf/extract.
type PDFExtractResponse struct {
	Document  PDFDocumentDetail     `json:"document"`
	Documents []PDFDocumentListItem `json:"documents"`
	Datasets  []Dataset             `json:"datasets"`
	Providers map[string]bool       `json:"providers"`
}

// PDFDeleteResponse is returned by DELETE /pdf/{id}.
type PDFDeleteResponse struct {
	Documents []PDFDocumentListItem `json:"documents"`
	Datasets  []Dataset             `json:"datasets"`
	Providers map[string]bool       `json:"providers"`
}

// PDFIngestTableResponse is returned by POST /pdf/{id}/tables/{idx}/ingest.
type PDFIngestTableResponse struct {
	Dataset  Dataset   `json:"dataset"`
	Datasets []Dataset `json:"datasets"`
}

// SchemaField defines one field in a dynamic Pydantic rationalization schema.
type SchemaField struct {
	Name        string `json:"name"`
	FieldType   string `json:"field_type"`
	Required    bool   `json:"required"`
	IsKey       bool   `json:"is_key"`
	Description string `json:"description,omitempty"`
}

// RationalizeRequest configures one datagrunt.rationalize() execution.
type RationalizeRequest struct {
	SchemaName        string        `json:"schema_name"`
	Fields            []SchemaField `json:"fields"`
	Prompt            string        `json:"prompt"`
	Provider          string        `json:"provider"`
	Model             string        `json:"model,omitempty"`
	APIKey            string        `json:"api_key,omitempty"`
	BaseURL           string        `json:"base_url,omitempty"`
	SecondaryProvider string        `json:"secondary_provider,omitempty"`
	SecondaryModel    string        `json:"secondary_model,omitempty"`
	SecondaryAPIKey   string        `json:"secondary_api_key,omitempty"`
	SecondaryBaseURL  string        `json:"secondary_base_url,omitempty"`
	Multimodal        bool          `json:"multimodal"`
	IncludeDisputed   bool          `json:"include_disputed"`
	ThinkingLevel     string        `json:"thinking_level,omitempty"`
	TableName         string        `json:"table_name,omitempty"`
	TimeoutS          float64       `json:"timeout_s,omitempty"`
}

// RationalizedSource cites one document element backing an extracted record.
type RationalizedSource struct {
	PageNumber int      `json:"page_number"`
	ElementID  string   `json:"element_id"`
	ScopePath  []string `json:"scope_path"`
}

// RationalizedItem represents one grounded record returned by datagrunt.rationalize().
type RationalizedItem struct {
	Status           string               `json:"status"`
	Key              []any                `json:"key,omitempty"`
	Record           map[string]any       `json:"record,omitempty"`
	DisputedFields   []string             `json:"disputed_fields"`
	GroundingQuotes  []string             `json:"grounding_quotes"`
	GroundingReasons []string             `json:"grounding_reasons"`
	Sources          []RationalizedSource `json:"sources"`
	Families         []string             `json:"families"`
}

// QuarantinedItem holds one rejected model output.
type QuarantinedItem struct {
	ModelID      string `json:"model_id"`
	UnitID       string `json:"unit_id"`
	Reason       string `json:"reason"`
	ErrorMessage string `json:"error_message"`
}

// FailedUnit holds one failed unit/model call.
type FailedUnit struct {
	UnitID  string `json:"unit_id"`
	ModelID string `json:"model_id"`
	Error   string `json:"error"`
}

// SkippedUnit holds one unit skipped prior to model execution.
type SkippedUnit struct {
	UnitID      string `json:"unit_id"`
	Reason      string `json:"reason"`
	PageNumbers []int  `json:"page_numbers"`
}

// ModelUsageTelemetry summarizes token usage and latency for one provider model.
type ModelUsageTelemetry struct {
	Requests     int     `json:"requests"`
	Retries      int     `json:"retries"`
	InputTokens  int     `json:"input_tokens"`
	OutputTokens int     `json:"output_tokens"`
	LatencyMS    float64 `json:"latency_ms"`
}

// RationalizeTelemetry holds run-wide rationalization metrics.
type RationalizeTelemetry struct {
	DocumentCount    int                            `json:"document_count"`
	UnitCount        int                            `json:"unit_count"`
	SkippedUnitCount int                            `json:"skipped_unit_count"`
	EmptyUnitCount   int                            `json:"empty_unit_count"`
	FailedUnitCount  int                            `json:"failed_unit_count"`
	QuarantinedCount int                            `json:"quarantined_count"`
	UsageByModel     map[string]ModelUsageTelemetry `json:"usage_by_model"`
}

// RationalizeResult is the structured result returned by datagrunt.rationalize().
type RationalizeResult struct {
	SchemaName       string               `json:"schema_name"`
	FieldNames       []string             `json:"field_names"`
	MinFamilies      int                  `json:"min_families"`
	RecordCount      int                  `json:"record_count"`
	NeedsReviewCount int                  `json:"needs_review_count"`
	QuarantinedCount int                  `json:"quarantined_count"`
	FailedUnitCount  int                  `json:"failed_unit_count"`
	SkippedUnitCount int                  `json:"skipped_unit_count"`
	Items            []RationalizedItem   `json:"items"`
	Quarantined      []QuarantinedItem    `json:"quarantined"`
	FailedUnits      []FailedUnit         `json:"failed_units"`
	SkippedUnits     []SkippedUnit        `json:"skipped_units"`
	Telemetry        RationalizeTelemetry `json:"telemetry"`
	Dataset          *Dataset             `json:"dataset,omitempty"`
}

// RationalizeResponse is returned by POST /pdf/{id}/rationalize.
type RationalizeResponse struct {
	Result    RationalizeResult     `json:"result"`
	Dataset   *Dataset              `json:"dataset,omitempty"`
	Datasets  []Dataset             `json:"datasets"`
	Documents []PDFDocumentListItem `json:"documents"`
}

// SyncedDataset describes a DuckDB dataset synced to Parquet for marimo notebooks.
type SyncedDataset struct {
	ShortTable   string `json:"short_table"`
	SchemaName   string `json:"schema_name"`
	TableName    string `json:"table_name"`
	RelativePath string `json:"relative_path"`
	RowCount     int    `json:"row_count"`
}

// SyncParquetResponse is returned by POST /datasets/sync-parquet.
type SyncParquetResponse struct {
	Datasets []SyncedDataset `json:"datasets"`
	Count    int             `json:"count"`
}
