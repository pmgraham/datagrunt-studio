package ui

import (
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io/fs"
	"sort"
	"strings"

	"github.com/pmgraham/datagrunt-studio/internal/secrets"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

//go:embed static/app.css static/htmx.min.js static/app.js
var embeddedStatic embed.FS

var assetVersion = computeAssetVersion()

func computeAssetVersion() string {
	h := sha256.New()
	for _, name := range []string{"static/app.css", "static/app.js"} {
		if data, err := embeddedStatic.ReadFile(name); err == nil {
			h.Write(data)
		}
	}
	return hex.EncodeToString(h.Sum(nil))[:12]
}

// AssetVersion returns a short content hash for cache-busting embedded CSS and JS.
func AssetVersion() string {
	return assetVersion
}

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
	priority := map[string]int{"imported": 0, "transformed": 1, "documents": 2, "rationalized": 3, "main": 4}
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
	case "pdf":
		return "PDF"
	case "rationalized":
		return "AI"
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
	ActiveTab  string // sql, clean, join, python
	SQL        string
	Datasets   []worker.Dataset
	SelectedID string
	CleanTable string
	JoinLeft   string
	JoinRight  string
	PythonCode string
	CastTypes  []string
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

// NotebookItem represents one marimo .py notebook file in Studio's notebooks directory.
type NotebookItem struct {
	Name    string
	ModTime string
}

// NotebooksVM holds state for rendering the Studio Notebooks sidebar rail.
type NotebooksVM struct {
	Notebooks      []NotebookItem
	ActiveFile     string
	SyncedDatasets []worker.SyncedDataset
}

// PageVM is the top-level view model for the Studio workspace page.
type PageVM struct {
	DatagruntVersion   string
	WorkspaceMode      string // "tabular", "pdf", or "notebooks"
	MarimoEnabled      bool
	ConfiguredKeyCount int
	Datasets           []worker.Dataset
	ActiveDatasetID    string
	Workbench          WorkbenchVM
	Results            ResultsVM
	PDF                PDFWorkspaceVM
	Notebooks          NotebooksVM
}

// PDFWorkspaceVM holds state for the PDF Extraction & Rationalization workspace.
type PDFWorkspaceVM struct {
	Documents        []worker.PDFDocumentListItem
	Active           *worker.PDFDocumentDetail
	ActiveTab        string // pages, markdown, tables, elements, figures, rationalize
	Providers        map[string]bool
	ErrorMessage     string
	RationalizeError string
	SchemaName       string
	Prompt           string
	TableName        string
	Provider         string
	Model            string
	PrimaryModels    []secrets.ModelOption
	Fields           []worker.SchemaField
}

// PDFPreset defines a quick-start rationalization schema template.
type PDFPreset struct {
	ID         string               `json:"id"`
	Label      string               `json:"label"`
	SchemaName string               `json:"schema_name"`
	Prompt     string               `json:"prompt"`
	Fields     []worker.SchemaField `json:"fields"`
}

// PDFPresets returns built-in schema templates for one-click rationalization setup.
func PDFPresets() []PDFPreset {
	return []PDFPreset{
		{
			ID:         "invoice",
			Label:      "Invoice Line Items",
			SchemaName: "InvoiceLineItem",
			Prompt:     "Extract every invoice line item with invoice number, vendor, invoice date, item description, quantity, unit price, and line total.",
			Fields: []worker.SchemaField{
				{Name: "invoice_number", FieldType: "str", Required: true, IsKey: true, Description: "Invoice identifier"},
				{Name: "vendor", FieldType: "str", Required: true, Description: "Issuing vendor or supplier"},
				{Name: "invoice_date", FieldType: "date", Required: false, Description: "ISO date YYYY-MM-DD"},
				{Name: "description", FieldType: "str", Required: true, IsKey: true, Description: "Line item description"},
				{Name: "quantity", FieldType: "float", Required: false, Description: "Item quantity"},
				{Name: "unit_price", FieldType: "float", Required: false, Description: "Price per unit"},
				{Name: "line_total", FieldType: "float", Required: true, Description: "Extended line total"},
			},
		},
		{
			ID:         "contract",
			Label:      "Contract Terms",
			SchemaName: "ContractTerm",
			Prompt:     "Extract key contractual metadata including counterparty name, effective date, expiration date, governing law, total contract value, and termination summary.",
			Fields: []worker.SchemaField{
				{Name: "party_name", FieldType: "str", Required: true, IsKey: true, Description: "Counterparty legal name"},
				{Name: "effective_date", FieldType: "date", Required: false, Description: "Agreement start date"},
				{Name: "expiration_date", FieldType: "date", Required: false, Description: "Agreement end or renewal date"},
				{Name: "governing_law", FieldType: "str", Required: false, Description: "Jurisdiction"},
				{Name: "total_value", FieldType: "float", Required: false, Description: "Total contract value"},
				{Name: "termination_clause", FieldType: "str", Required: false, Description: "Summary of termination terms"},
			},
		},
		{
			ID:         "financial",
			Label:      "Financial KPIs",
			SchemaName: "FinancialMetric",
			Prompt:     "Extract all reported financial metrics and KPIs with metric name, reporting period, numeric value, unit/currency, and contextual notes.",
			Fields: []worker.SchemaField{
				{Name: "metric_name", FieldType: "str", Required: true, IsKey: true, Description: "KPI or line item label"},
				{Name: "period", FieldType: "str", Required: true, IsKey: true, Description: "Fiscal period or quarter"},
				{Name: "value", FieldType: "float", Required: true, Description: "Reported numeric figure"},
				{Name: "unit", FieldType: "str", Required: false, Description: "Currency or unit (USD, %, M)"},
				{Name: "notes", FieldType: "str", Required: false, Description: "Footnotes or qualification"},
			},
		},
		{
			ID:         "custom",
			Label:      "Custom Schema",
			SchemaName: "ExtractedRecord",
			Prompt:     "Extract structured records from this document according to the defined fields.",
			Fields: []worker.SchemaField{
				{Name: "item_id", FieldType: "str", Required: true, IsKey: true, Description: "Unique record identifier"},
				{Name: "title", FieldType: "str", Required: true, Description: "Primary label or title"},
				{Name: "value", FieldType: "str", Required: false, Description: "Associated value"},
			},
		},
	}
}

// DefaultPDFSchemaFields returns the default schema fields shown before user customization.
func DefaultPDFSchemaFields() []worker.SchemaField {
	return PDFPresets()[0].Fields
}

// ProviderConfigured reports whether a provider key is set in server environment.
func ProviderConfigured(providers map[string]bool, name string) bool {
	if providers == nil {
		return false
	}
	return providers[name]
}

// FormatTokenSummary formats aggregate input/output tokens and latency across models.
func FormatTokenSummary(t worker.RationalizeTelemetry) string {
	var inTok, outTok int
	var latMS float64
	for _, u := range t.UsageByModel {
		inTok += u.InputTokens
		outTok += u.OutputTokens
		latMS += u.LatencyMS
	}
	if inTok == 0 && outTok == 0 && latMS == 0 {
		return fmt.Sprintf("%d units", t.UnitCount)
	}
	return fmt.Sprintf("%s in / %s out tok · %.0f ms", FormatCount(inTok), FormatCount(outTok), latMS)
}

// UniquePages returns sorted unique page numbers cited by a rationalized record.
func UniquePages(sources []worker.RationalizedSource) []int {
	seen := make(map[int]bool, len(sources))
	out := make([]int, 0, len(sources))
	for _, s := range sources {
		if s.PageNumber > 0 && !seen[s.PageNumber] {
			seen[s.PageNumber] = true
			out = append(out, s.PageNumber)
		}
	}
	sort.Ints(out)
	return out
}

// StatusBadgeClass returns styling classes for a rationalization record status.
func StatusBadgeClass(status string) string {
	switch status {
	case "consensus":
		return "bg-emerald-500/15 text-emerald-500 border-emerald-500/30"
	case "single_model":
		return "bg-sky-500/15 text-sky-500 border-sky-500/30"
	case "disputed", "ungrounded":
		return "bg-amber-500/15 text-amber-500 border-amber-500/30"
	default:
		return "bg-elevated text-ink-secondary border-subtle"
	}
}

// RouteBadgeClass returns styling classes for a PDF page extraction route.
func RouteBadgeClass(route string) string {
	switch route {
	case "digital":
		return "bg-emerald-500/15 text-emerald-500 border-emerald-500/30"
	case "hybrid":
		return "bg-sky-500/15 text-sky-500 border-sky-500/30"
	case "vision":
		return "bg-amber-500/15 text-amber-500 border-amber-500/30"
	default:
		return "bg-elevated text-ink-secondary border-subtle"
	}
}

// FormatRationalizeJSON returns indented JSON for a rationalization result.
func FormatRationalizeJSON(res worker.RationalizeResult) string {
	records := make([]map[string]any, 0, len(res.Items))
	for _, item := range res.Items {
		records = append(records, map[string]any{
			"status":           item.Status,
			"record":           item.Record,
			"disputed_fields":  item.DisputedFields,
			"grounding_quotes": item.GroundingQuotes,
			"sources":          item.Sources,
		})
	}
	payload := map[string]any{
		"schema_name":        res.SchemaName,
		"record_count":       res.RecordCount,
		"needs_review_count": res.NeedsReviewCount,
		"quarantined_count":  res.QuarantinedCount,
		"items":              records,
		"telemetry":          res.Telemetry,
	}
	b, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		return "{}"
	}
	return string(b)
}
