package web_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"html"
	"io"
	"io/fs"
	"log/slog"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/web"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

const testOrigin = "http://127.0.0.1:3000"

type fakeWorker struct {
	datasets                []worker.Dataset
	lastRationalize         worker.RationalizeRequest
	rationalizeCalled       bool
	lastPDFExtract          worker.PDFExtractOptions
	lastPreviewReq          worker.StagedPreviewRequest
	stagedColumns           []string
	stagedColumnsNormalized []string
	stagedFiles             map[string][]byte
	exportFilename          string
	pdfExportFilename       string
	syncParquetCalls        int
}

func (f *fakeWorker) Health(_ context.Context) (worker.HealthInfo, error) {
	return worker.HealthInfo{Status: "ok", DatagruntVersion: "5.7.0"}, nil
}

func (f *fakeWorker) ListDatasets(_ context.Context) ([]worker.Dataset, error) {
	return f.datasets, nil
}

func (f *fakeWorker) StageFiles(_ context.Context, files []worker.UploadPart) ([]worker.StagedFile, error) {
	cols := f.stagedColumns
	if cols == nil {
		cols = []string{"First Name", "Total Amount ($)"}
	}
	normCols := f.stagedColumnsNormalized
	if normCols == nil {
		normCols = []string{"first_name", "total_amount"}
	}
	out := make([]worker.StagedFile, 0, len(files))
	for _, p := range files {
		data, _ := io.ReadAll(p.Reader)
		if f.stagedFiles == nil {
			f.stagedFiles = make(map[string][]byte)
		}
		f.stagedFiles[p.Filename] = data
		out = append(out, worker.StagedFile{
			StagedID:          "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
			Filename:          p.Filename,
			SourceType:        "csv",
			Columns:           cols,
			ColumnsNormalized: normCols,
			Rows:              [][]string{{"Alice", "100"}},
		})
	}
	return out, nil
}

func (f *fakeWorker) PreviewStaged(_ context.Context, _ string, req worker.StagedPreviewRequest) (worker.StagedPreview, error) {
	f.lastPreviewReq = req
	cols := f.stagedColumns
	if cols == nil {
		cols = []string{"First Name", "Total Amount ($)"}
	}
	normCols := f.stagedColumnsNormalized
	if normCols == nil {
		normCols = []string{"first_name", "total_amount"}
	}
	return worker.StagedPreview{
		Columns:           cols,
		ColumnsNormalized: normCols,
		Rows:              [][]string{{"Alice", "100"}},
	}, nil
}

func (f *fakeWorker) ConfirmImport(_ context.Context, _ []worker.ConfirmItem) (worker.ConfirmResponse, error) {
	return worker.ConfirmResponse{Datasets: f.datasets, ImportedIDs: []string{"ds1"}}, nil
}

func (f *fakeWorker) DeleteDataset(_ context.Context, _ string) ([]worker.Dataset, error) {
	return nil, nil
}

func (f *fakeWorker) CastColumn(_ context.Context, _ string, _ worker.CastRequest) (worker.CastResponse, error) {
	return worker.CastResponse{OK: true, Datasets: f.datasets}, nil
}

func (f *fakeWorker) MoveSchema(_ context.Context, _ string, _ string) ([]worker.Dataset, error) {
	return f.datasets, nil
}

func (f *fakeWorker) RunQuery(_ context.Context, req worker.QueryRequest) (worker.QueryResponse, error) {
	var materialized *worker.Dataset
	if req.MaterializeAs != nil && strings.TrimSpace(*req.MaterializeAs) != "" {
		name := strings.TrimSpace(*req.MaterializeAs)
		materialized = &worker.Dataset{
			ID:         "mat1",
			Name:       name,
			SourceType: "query",
			Table:      "session.derived." + name,
			ShortTable: "derived." + name,
			Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}, {Name: "sku", Type: "VARCHAR"}},
			RowCount:   1,
			SchemaName: "derived",
		}
	}
	return worker.QueryResponse{
		DurationMS: 2.5,
		Statements: []worker.QueryStatement{{
			Statement:    req.SQL,
			Columns:      []string{"id", "sku"},
			ColumnTypes:  []string{"INTEGER", "VARCHAR"},
			Rows:         [][]any{{1, "<script>alert(1)</script>"}},
			HasResultSet: true,
		}},
		Datasets:     f.datasets,
		Materialized: materialized,
	}, nil
}

func (f *fakeWorker) PageQuery(_ context.Context, req worker.PageRequest) (worker.PageResponse, error) {
	return worker.PageResponse{
		Columns:     []string{"id", "sku"},
		ColumnTypes: []string{"INTEGER", "VARCHAR"},
		Rows:        [][]any{{1, "<script>alert(1)</script>"}},
		Total:       1,
		Offset:      req.Offset,
		Limit:       req.Limit,
		DurationMS:  1.4,
	}, nil
}

func (f *fakeWorker) Export(_ context.Context, req worker.ExportRequest) (*worker.ExportStream, error) {
	fn := req.Filename + "." + req.Format
	if f.exportFilename != "" {
		fn = f.exportFilename
	}
	return &worker.ExportStream{
		Body:        io.NopCloser(strings.NewReader("id,sku\n1,test\n")),
		ContentType: "text/csv; charset=utf-8",
		Filename:    fn,
	}, nil
}

func (f *fakeWorker) ResetSession(_ context.Context) ([]worker.Dataset, error) {
	return f.datasets, nil
}

func (f *fakeWorker) ListPDFs(_ context.Context) (worker.PDFListResponse, error) {
	return worker.PDFListResponse{
		Documents: []worker.PDFDocumentListItem{{
			DocID:         "11111111111111111111111111111111",
			Filename:      "invoice.pdf",
			PageCount:     1,
			ElementCount:  4,
			TableCount:    1,
			ElementsTable: "documents.invoice",
		}},
		Providers: map[string]bool{"gemini": true, "anthropic": false, "openai": false, "ollama": true},
	}, nil
}

func (f *fakeWorker) GetPDF(_ context.Context, docID string) (worker.PDFDetailResponse, error) {
	return worker.PDFDetailResponse{
		Document: worker.PDFDocumentDetail{
			DocID:         docID,
			Filename:      "invoice.pdf",
			OCR:           "auto",
			DPI:           200,
			PageCount:     1,
			ElementCount:  4,
			TableCount:    1,
			ElementsTable: "documents.invoice",
			Pages:         []worker.PDFPageSummary{{PageNumber: 1, WidthPt: 612, HeightPt: 792, Status: "ok", Route: "digital", ElementCount: 4, HasPreview: true}},
			Markdown:      "# Invoice INV-100",
		},
		Documents: []worker.PDFDocumentListItem{{DocID: docID, Filename: "invoice.pdf", PageCount: 1, ElementCount: 4}},
		Providers: map[string]bool{"gemini": true, "ollama": true},
	}, nil
}

func (f *fakeWorker) ExtractPDF(_ context.Context, file worker.UploadPart, opts worker.PDFExtractOptions) (worker.PDFExtractResponse, error) {
	f.lastPDFExtract = opts
	_, _ = io.Copy(io.Discard, file.Reader)
	doc := worker.PDFDocumentDetail{
		DocID:         "22222222222222222222222222222222",
		Filename:      file.Filename,
		OCR:           opts.OCR,
		DPI:           opts.DPI,
		PageCount:     1,
		ElementCount:  3,
		ElementsTable: "documents.uploaded",
		Pages:         []worker.PDFPageSummary{{PageNumber: 1, Status: "ok", Route: "digital", HasPreview: true}},
		Markdown:      "Extracted content",
	}
	return worker.PDFExtractResponse{
		Document:  doc,
		Documents: []worker.PDFDocumentListItem{{DocID: doc.DocID, Filename: doc.Filename, PageCount: 1}},
		Datasets:  f.datasets,
		Providers: map[string]bool{"gemini": true, "ollama": true},
	}, nil
}

func (f *fakeWorker) DeletePDF(_ context.Context, _ string) (worker.PDFDeleteResponse, error) {
	return worker.PDFDeleteResponse{Datasets: f.datasets, Providers: map[string]bool{"gemini": true}}, nil
}

func (f *fakeWorker) IngestPDFTable(_ context.Context, _ string, _ int) (worker.PDFIngestTableResponse, error) {
	return worker.PDFIngestTableResponse{
		Dataset:  worker.Dataset{ID: "tbl1", ShortTable: "documents.invoice_table_1", RowCount: 5},
		Datasets: f.datasets,
	}, nil
}

func (f *fakeWorker) FetchPDFPageImage(_ context.Context, _ string, _ int) (*worker.ExportStream, error) {
	return &worker.ExportStream{
		Body:        io.NopCloser(bytes.NewReader([]byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'})),
		ContentType: "image/png",
		Filename:    "page_1.png",
	}, nil
}

func (f *fakeWorker) FetchPDFFigureImage(_ context.Context, _ string, name string) (*worker.ExportStream, error) {
	return &worker.ExportStream{
		Body:        io.NopCloser(bytes.NewReader([]byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'})),
		ContentType: "image/png",
		Filename:    name,
	}, nil
}

func (f *fakeWorker) ExportPDF(_ context.Context, _ string, format string) (*worker.ExportStream, error) {
	fn := "invoice." + format
	if f.pdfExportFilename != "" {
		fn = f.pdfExportFilename
	}
	return &worker.ExportStream{
		Body:        io.NopCloser(strings.NewReader("# Exported PDF\n")),
		ContentType: "text/markdown; charset=utf-8",
		Filename:    fn,
	}, nil
}

func (f *fakeWorker) RationalizePDF(_ context.Context, _ string, req worker.RationalizeRequest) (worker.RationalizeResponse, error) {
	f.rationalizeCalled = true
	f.lastRationalize = req
	ds := &worker.Dataset{ID: "rat1", ShortTable: "rationalized.invoice_rationalized", RowCount: 1}
	return worker.RationalizeResponse{
		Result: worker.RationalizeResult{
			SchemaName:  req.SchemaName,
			FieldNames:  []string{"invoice_number"},
			MinFamilies: 1,
			RecordCount: 1,
			Items: []worker.RationalizedItem{{
				Status:          "single_model",
				Record:          map[string]any{"invoice_number": "INV-100"},
				GroundingQuotes: []string{"Invoice INV-100"},
				Sources:         []worker.RationalizedSource{{PageNumber: 1, ElementID: "el-1"}},
			}},
			Dataset: ds,
		},
		Dataset:   ds,
		Datasets:  f.datasets,
		Documents: []worker.PDFDocumentListItem{{DocID: "11111111111111111111111111111111", Filename: "invoice.pdf", HasRationalization: true}},
	}, nil
}

func (f *fakeWorker) SyncDatasetsParquet(_ context.Context) (worker.SyncParquetResponse, error) {
	f.syncParquetCalls++
	items := make([]worker.SyncedDataset, 0, len(f.datasets))
	for _, ds := range f.datasets {
		tbl := ds.ShortTable
		if idx := strings.LastIndex(tbl, "."); idx >= 0 {
			tbl = tbl[idx+1:]
		}
		items = append(items, worker.SyncedDataset{
			ShortTable:   ds.ShortTable,
			SchemaName:   ds.SchemaName,
			TableName:    tbl,
			RelativePath: "_studio_data/" + ds.SchemaName + "/" + tbl + ".parquet",
			RowCount:     ds.RowCount,
		})
	}
	return worker.SyncParquetResponse{Datasets: items, Count: len(items)}, nil
}

func newTestServer() (*web.Server, *http.Cookie) {
	fw := &fakeWorker{
		datasets: []worker.Dataset{{
			ID:         "ds1",
			Name:       "raw_sales_data.csv",
			SourceType: "csv",
			Table:      "session.imported.raw_sales_data",
			ShortTable: "imported.raw_sales_data",
			Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}, {Name: "sku", Type: "VARCHAR"}},
			RowCount:   1,
			SchemaName: "imported",
		}},
	}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	return srv, rec.Result().Cookies()[0]
}

func extractHiddenJSONData(t *testing.T, docHTML, id string) []byte {
	t.Helper()
	if strings.Contains(docHTML, `<script id="`+id+`"`) || strings.Contains(docHTML, `id="`+id+`" type="application/json"`) {
		t.Fatalf("data block #%s must not be rendered as a <script> tag (HTMX allowScriptTags:false strips all <script> tags)", id)
	}
	re := regexp.MustCompile(`<div\s+id="` + regexp.QuoteMeta(id) + `"\s+hidden\s+aria-hidden="true">([^<]*)</div>`)
	m := re.FindStringSubmatch(docHTML)
	if len(m) != 2 {
		t.Fatalf("expected hidden non-script container #%s in HTML", id)
	}
	return []byte(html.UnescapeString(m[1]))
}

func TestHomeRendersEscapedHTMLAndStrictHeaders(t *testing.T) {
	srv, _ := newTestServer()
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", rec.Code)
	}
	body := rec.Body.String()
	if !strings.Contains(body, "Datagrunt Studio") {
		t.Fatal("missing app title")
	}
	// Verify templ auto-escaped untrusted database cell content (XSS prevention).
	if strings.Contains(body, "<script>alert(1)</script>") {
		t.Fatal("untrusted cell content was NOT HTML-escaped!")
	}
	if !strings.Contains(body, "&lt;script&gt;alert(1)&lt;/script&gt;") {
		t.Fatal("expected escaped cell content in rendered table")
	}
	rawCatalog := extractHiddenJSONData(t, body, "sql-schema-data")
	var catalog struct {
		Tables []struct {
			ShortTable string `json:"short_table"`
		} `json:"tables"`
	}
	if err := json.Unmarshal(rawCatalog, &catalog); err != nil {
		t.Fatalf("failed to parse #sql-schema-data JSON: %v (raw=%q)", err, string(rawCatalog))
	}
	foundTable := false
	for _, tbl := range catalog.Tables {
		if tbl.ShortTable == "imported.raw_sales_data" {
			foundTable = true
			break
		}
	}
	if !foundTable {
		t.Fatalf("expected imported.raw_sales_data in #sql-schema-data JSON, got %+v", catalog.Tables)
	}
	if !strings.Contains(body, "SELECT *\nFROM imported.raw_sales_data") {
		t.Fatal("expected stacked SELECT *\\nFROM imported.raw_sales_data default query")
	}
	if !strings.Contains(body, `id="sql-autocomplete"`) {
		t.Fatal("expected SQL autocomplete listbox in page")
	}
}

func TestQueryRunAndExportEnforceCSRFAndDownloadHeaders(t *testing.T) {
	srv, csrfCookie := newTestServer()

	// Run query with valid CSRF
	form := url.Values{"sql": {"SELECT * FROM imported.raw_sales_data"}}
	req := httptest.NewRequest(http.MethodPost, testOrigin+"/query/run", strings.NewReader(form.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("X-CSRF-Token", csrfCookie.Value)
	req.AddCookie(csrfCookie)
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /query/run, got %d: %s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "studio-table") {
		t.Fatal("expected results table HTML fragment")
	}

	// Export CSV via form CSRF field
	expForm := url.Values{
		"csrf_token": {csrfCookie.Value},
		"sql":        {"SELECT * FROM imported.raw_sales_data"},
		"format":     {"csv"},
		"filename":   {"sales"},
	}
	expReq := httptest.NewRequest(http.MethodPost, testOrigin+"/export", strings.NewReader(expForm.Encode()))
	expReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	expReq.AddCookie(csrfCookie)
	expRec := httptest.NewRecorder()
	srv.ServeHTTP(expRec, expReq)
	if expRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /export, got %d", expRec.Code)
	}
	if !strings.Contains(expRec.Header().Get("Content-Disposition"), "attachment;") {
		t.Fatalf("expected attachment Content-Disposition, got %q", expRec.Header().Get("Content-Disposition"))
	}
	if expRec.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatal("expected nosniff header on download")
	}
}

func TestStageUploadRejectsFakeParquetAndAcceptsCSV(t *testing.T) {
	srv, csrfCookie := newTestServer()

	upload := func(name string, data []byte) *httptest.ResponseRecorder {
		var buf bytes.Buffer
		mw := multipart.NewWriter(&buf)
		fw, _ := mw.CreateFormFile("files", name)
		_, _ = fw.Write(data)
		_ = mw.Close()

		req := httptest.NewRequest(http.MethodPost, testOrigin+"/datasets/stage", &buf)
		req.Header.Set("Content-Type", mw.FormDataContentType())
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec
	}

	bad := upload("evil.parquet", []byte("not-parquet"))
	if bad.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for fake parquet, got %d", bad.Code)
	}

	ok := upload("good.csv", []byte("id,name\n1,alpha\n"))
	if ok.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid csv, got %d: %s", ok.Code, ok.Body.String())
	}
}

func TestPagePartialSwapPreservesSearchInputFocus(t *testing.T) {
	srv, csrfCookie := newTestServer()

	form := url.Values{
		"sql":    {"SELECT * FROM imported.raw_sales_data"},
		"search": {"East"},
		"limit":  {"50"},
	}
	req := httptest.NewRequest(http.MethodPost, testOrigin+"/query/page", strings.NewReader(form.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("X-CSRF-Token", csrfCookie.Value)
	req.Header.Set("HX-Target", "results-table-container")
	req.AddCookie(csrfCookie)
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from partial /query/page, got %d", rec.Code)
	}
	body := rec.Body.String()
	if strings.Contains(body, `id="results-search"`) {
		t.Fatal("partial filter swap must not replace #results-search input (causes focus loss)")
	}
	if !strings.Contains(body, `id="results-meta" hx-swap-oob="outerHTML"`) {
		t.Fatal("expected OOB update for #results-meta")
	}
	if !strings.Contains(body, `id="results-pager" hx-swap-oob="outerHTML"`) {
		t.Fatal("expected OOB update for #results-pager")
	}
}

func TestPDFWorkspaceExtractRationalizeAndProxy(t *testing.T) {
	srv, csrfCookie := newTestServer()

	// Switch to PDF Studio workspace
	wsReq := httptest.NewRequest(http.MethodGet, testOrigin+"/workspace/pdf", nil)
	wsRec := httptest.NewRecorder()
	srv.ServeHTTP(wsRec, wsReq)
	if wsRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for /workspace/pdf, got %d", wsRec.Code)
	}
	if !strings.Contains(wsRec.Body.String(), "invoice.pdf") {
		t.Fatal("expected active PDF filename in PDF workspace HTML")
	}

	// Upload rejects non-PDF magic bytes
	uploadPDF := func(name string, payload []byte) *httptest.ResponseRecorder {
		var buf bytes.Buffer
		mw := multipart.NewWriter(&buf)
		_ = mw.WriteField("ocr", "never")
		_ = mw.WriteField("dpi", "150")
		fw, _ := mw.CreateFormFile("file", name)
		_, _ = fw.Write(payload)
		_ = mw.Close()

		req := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/extract", &buf)
		req.Header.Set("Content-Type", mw.FormDataContentType())
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec
	}

	bad := uploadPDF("spoofed.pdf", []byte("not a real pdf"))
	if bad.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for non-PDF header, got %d", bad.Code)
	}

	ok := uploadPDF("report.pdf", []byte("%PDF-1.4\n%%EOF\n"))
	if ok.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid PDF upload, got %d: %s", ok.Code, ok.Body.String())
	}
	if !strings.Contains(ok.Body.String(), "report.pdf") {
		t.Fatal("expected extracted PDF filename in response")
	}

	// Page image proxy returns PNG with nosniff
	imgReq := httptest.NewRequest(http.MethodGet, testOrigin+"/pdf/11111111111111111111111111111111/page/1", nil)
	imgRec := httptest.NewRecorder()
	srv.ServeHTTP(imgRec, imgReq)
	if imgRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for page image, got %d", imgRec.Code)
	}
	if imgRec.Header().Get("Content-Type") != "image/png" || imgRec.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("unexpected image headers: ct=%q nosniff=%q", imgRec.Header().Get("Content-Type"), imgRec.Header().Get("X-Content-Type-Options"))
	}

	// Rationalize POST returns grounded records + DuckDB SQL button
	form := url.Values{
		"schema_name":       {"InvoiceSummary"},
		"prompt":            {"Extract invoice numbers"},
		"provider":          {"gemini"},
		"field_name":        {"invoice_number"},
		"field_type":        {"str"},
		"field_required":    {"true"},
		"field_is_key":      {"true"},
		"field_description": {"Invoice ID"},
		"multimodal":        {"true"},
	}
	ratReq := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(form.Encode()))
	ratReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	ratReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	ratReq.AddCookie(csrfCookie)
	ratRec := httptest.NewRecorder()
	srv.ServeHTTP(ratRec, ratReq)
	if ratRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /pdf/{id}/rationalize, got %d: %s", ratRec.Code, ratRec.Body.String())
	}
	ratBody := ratRec.Body.String()
	if !strings.Contains(ratBody, "INV-100") || !strings.Contains(ratBody, "rationalized.invoice_rationalized") {
		t.Fatalf("expected rationalized record and DuckDB table button in HTML: %s", ratBody)
	}
}

func TestProviderAPIKeyModalNeverEchoesSecretAndInjectsIntoRationalize(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	fw := &fakeWorker{}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        t.TempDir(),
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	// Missing CSRF token fails closed
	noCSRF := httptest.NewRequest(http.MethodPost, testOrigin+"/settings/keys/gemini", strings.NewReader("value=AIzaSySuperSecret5678"))
	noCSRF.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	noCSRFRec := httptest.NewRecorder()
	srv.ServeHTTP(noCSRFRec, noCSRF)
	if noCSRFRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF, got %d", noCSRFRec.Code)
	}

	// Save key with valid CSRF
	saveReq := httptest.NewRequest(http.MethodPost, testOrigin+"/settings/keys/gemini", strings.NewReader("value=AIzaSySuperSecret5678"))
	saveReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	saveReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	saveReq.AddCookie(csrfCookie)
	saveRec := httptest.NewRecorder()
	srv.ServeHTTP(saveRec, saveReq)
	if saveRec.Code != http.StatusOK {
		t.Fatalf("expected 200 saving key, got %d: %s", saveRec.Code, saveRec.Body.String())
	}
	saveBody := saveRec.Body.String()
	if strings.Contains(saveBody, "AIzaSySuperSecret") {
		t.Fatal("full API key was leaked into HTML response!")
	}
	if !strings.Contains(saveBody, "••••5678") {
		t.Fatalf("expected masked last-4 hint in modal response, got: %s", saveBody)
	}

	// Rationalize without inline api_key automatically injects saved key from providers.json
	form := url.Values{
		"schema_name":    {"DocSpec"},
		"prompt":         {"Extract fields"},
		"provider":       {"gemini"},
		"field_name":     {"part_number"},
		"field_type":     {"str"},
		"field_required": {"true"},
		"field_is_key":   {"true"},
	}
	ratReq := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(form.Encode()))
	ratReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	ratReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	ratReq.AddCookie(csrfCookie)
	ratRec := httptest.NewRecorder()
	srv.ServeHTTP(ratRec, ratReq)
	if ratRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from rationalize, got %d", ratRec.Code)
	}
	if fw.lastRationalize.APIKey != "AIzaSySuperSecret5678" {
		t.Fatalf("expected saved key to be injected into worker request, got %q", fw.lastRationalize.APIKey)
	}

	// Delete removes saved key
	delReq := httptest.NewRequest(http.MethodDelete, testOrigin+"/settings/keys/gemini", nil)
	delReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	delReq.AddCookie(csrfCookie)
	delRec := httptest.NewRecorder()
	srv.ServeHTTP(delRec, delReq)
	if delRec.Code != http.StatusOK {
		t.Fatalf("expected 200 deleting key, got %d", delRec.Code)
	}
	if strings.Contains(delRec.Body.String(), "••••5678") {
		t.Fatal("deleted key hint still appeared in modal response")
	}
}

func TestDNSRebindingRejectedBeforeCSRF(t *testing.T) {
	srv, csrfCookie := newTestServer()

	// Rebound GET must be blocked 403 and must NOT issue a studio_csrf cookie.
	getReq := httptest.NewRequest(http.MethodGet, "http://evil.com:3000/", nil)
	getRec := httptest.NewRecorder()
	srv.ServeHTTP(getRec, getReq)
	if getRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for Host: evil.com:3000, got %d", getRec.Code)
	}
	if len(getRec.Result().Cookies()) != 0 {
		t.Fatalf("DNS-rebound request must not mint CSRF cookie: %+v", getRec.Result().Cookies())
	}

	// Rebound POST must be blocked 403 even with valid CSRF token and Sec-Fetch-Site: same-origin.
	postReq := httptest.NewRequest(http.MethodPost, "http://evil.com:3000/query/run", strings.NewReader("sql=SELECT+1"))
	postReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	postReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	postReq.Header.Set("Sec-Fetch-Site", "same-origin")
	postReq.AddCookie(csrfCookie)
	postRec := httptest.NewRecorder()
	srv.ServeHTTP(postRec, postReq)
	if postRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for rebound POST, got %d", postRec.Code)
	}
}

func TestQueryStringSecretsRejectedAndBodyLimitsEnforced(t *testing.T) {
	t.Setenv("GEMINI_API_KEY", "")
	fw := &fakeWorker{}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        t.TempDir(),
		SecretsDir:     t.TempDir(),
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	// 1. Key save with ?value= in URL query string -> 400
	qKeyReq := httptest.NewRequest(http.MethodPost, testOrigin+"/settings/keys/gemini?value=AIzaSyLeakyKey1234", nil)
	qKeyReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	qKeyReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	qKeyReq.AddCookie(csrfCookie)
	qKeyRec := httptest.NewRecorder()
	srv.ServeHTTP(qKeyRec, qKeyReq)
	if qKeyRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for query-string value on /settings/keys, got %d", qKeyRec.Code)
	}

	// 2. Key save body exceeding 8 KiB -> 400
	oversizedKey := "value=" + strings.Repeat("A", 9*1024)
	bigKeyReq := httptest.NewRequest(http.MethodPost, testOrigin+"/settings/keys/gemini", strings.NewReader(oversizedKey))
	bigKeyReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	bigKeyReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	bigKeyReq.AddCookie(csrfCookie)
	bigKeyRec := httptest.NewRecorder()
	srv.ServeHTTP(bigKeyRec, bigKeyReq)
	if bigKeyRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for >8KiB /settings/keys body, got %d", bigKeyRec.Code)
	}

	// 3. Rationalize with ?api_key= or ?secondary_api_key= in query string -> 400
	baseForm := url.Values{
		"schema_name":    {"DocSpec"},
		"prompt":         {"Extract"},
		"provider":       {"gemini"},
		"field_name":     {"id"},
		"field_type":     {"str"},
		"field_required": {"true"},
	}
	for _, qp := range []string{"api_key=sk-leak", "secondary_api_key=sk-leak2", "password=pw", "value=v"} {
		fw.rationalizeCalled = false
		req := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/11111111111111111111111111111111/rationalize?"+qp, strings.NewReader(baseForm.Encode()))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 for query param %q on rationalize, got %d", qp, rec.Code)
		}
		if fw.rationalizeCalled {
			t.Fatalf("worker must not be called when query secret %q is present", qp)
		}
	}

	// 4. Rationalize body exceeding 1 MiB -> 400
	bigRatBody := "prompt=" + strings.Repeat("x", (1<<20)+1024)
	bigRatReq := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(bigRatBody))
	bigRatReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	bigRatReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	bigRatReq.AddCookie(csrfCookie)
	bigRatRec := httptest.NewRecorder()
	srv.ServeHTTP(bigRatRec, bigRatReq)
	if bigRatRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for >1MiB rationalize body, got %d", bigRatRec.Code)
	}

	// 5. PDF extract with ?password= in query string -> 400
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	fwPart, _ := mw.CreateFormFile("file", "locked.pdf")
	_, _ = fwPart.Write([]byte("%PDF-1.4\n%%EOF\n"))
	_ = mw.Close()
	qPDFReq := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/extract?password=secret", &buf)
	qPDFReq.Header.Set("Content-Type", mw.FormDataContentType())
	qPDFReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	qPDFReq.AddCookie(csrfCookie)
	qPDFRec := httptest.NewRecorder()
	srv.ServeHTTP(qPDFRec, qPDFReq)
	if qPDFRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for ?password= in query string on /pdf/extract, got %d", qPDFRec.Code)
	}

	// 6. PDF extract with password in multipart body succeeds and forwards password.
	var okBuf bytes.Buffer
	okMW := multipart.NewWriter(&okBuf)
	_ = okMW.WriteField("password", "multipart-secret")
	okPart, _ := okMW.CreateFormFile("file", "locked.pdf")
	_, _ = okPart.Write([]byte("%PDF-1.4\n%%EOF\n"))
	_ = okMW.Close()
	okPDFReq := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/extract", &okBuf)
	okPDFReq.Header.Set("Content-Type", okMW.FormDataContentType())
	okPDFReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	okPDFReq.AddCookie(csrfCookie)
	okPDFRec := httptest.NewRecorder()
	srv.ServeHTTP(okPDFRec, okPDFReq)
	if okPDFRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for multipart password on /pdf/extract, got %d: %s", okPDFRec.Code, okPDFRec.Body.String())
	}
	if fw.lastPDFExtract.Password != "multipart-secret" {
		t.Fatalf("expected multipart password forwarded to worker, got %q", fw.lastPDFExtract.Password)
	}
}

func TestRationalizeValidatesInlineOllamaURLs(t *testing.T) {
	fw := &fakeWorker{}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        t.TempDir(),
		SecretsDir:     t.TempDir(),
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	postRat := func(extra url.Values) *httptest.ResponseRecorder {
		fw.rationalizeCalled = false
		form := url.Values{
			"schema_name":    {"DocSpec"},
			"prompt":         {"Extract"},
			"field_name":     {"id"},
			"field_type":     {"str"},
			"field_required": {"true"},
		}
		for k, v := range extra {
			form[k] = v
		}
		req := httptest.NewRequest(http.MethodPost, testOrigin+"/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(form.Encode()))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec
	}

	// Primary Ollama SSRF / query injection rejected 400 before calling worker.
	for _, badURL := range []string{
		"http://169.254.169.254/latest",
		"https://169.254.169.254",
		"https://10.0.0.1",
		"http://127.0.0.1:8001/health?",
		"http://user:pass@127.0.0.1:11434",
	} {
		rec := postRat(url.Values{"provider": {"ollama"}, "base_url": {badURL}})
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 for invalid primary Ollama URL %q, got %d", badURL, rec.Code)
		}
		if fw.rationalizeCalled {
			t.Fatalf("worker must not be called for invalid primary Ollama URL %q", badURL)
		}
	}

	// Secondary Ollama invalid URL rejected 400 before calling worker.
	recSec := postRat(url.Values{
		"provider":           {"gemini"},
		"secondary_provider": {"ollama"},
		"secondary_base_url": {"https://10.0.0.1"},
	})
	if recSec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid secondary Ollama URL, got %d", recSec.Code)
	}
	if fw.rationalizeCalled {
		t.Fatal("worker must not be called for invalid secondary Ollama URL")
	}

	// Valid loopback Ollama URL is normalized and forwarded.
	recOK := postRat(url.Values{"provider": {"ollama"}, "base_url": {"http://127.0.0.1:11434"}})
	if recOK.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid loopback Ollama URL, got %d: %s", recOK.Code, recOK.Body.String())
	}
	if fw.lastRationalize.BaseURL != "http://127.0.0.1:11434/v1" {
		t.Fatalf("expected normalized Ollama URL, got %q", fw.lastRationalize.BaseURL)
	}
}

func TestKeysModalDisplaysCollapsedPathAndNeverLeaksOSPathOnError(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	secretsDir := filepath.Join(fakeHome, ".config", "datagrunt-studio")
	if err := os.MkdirAll(secretsDir, 0o700); err != nil {
		t.Fatalf("mkdir secretsDir: %v", err)
	}
	dataDir := t.TempDir()

	fw := &fakeWorker{}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        dataDir,
		SecretsDir:     secretsDir,
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	// GET /settings/keys shows collapsed ~/.config/datagrunt-studio/providers.json, never raw fakeHome.
	modalRec := httptest.NewRecorder()
	srv.ServeHTTP(modalRec, httptest.NewRequest(http.MethodGet, testOrigin+"/settings/keys", nil))
	if modalRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /settings/keys, got %d", modalRec.Code)
	}
	modalBody := modalRec.Body.String()
	if strings.Contains(modalBody, fakeHome) {
		t.Fatalf("raw server home path leaked in keys modal HTML: %s", fakeHome)
	}
	if !strings.Contains(modalBody, "~/.config/datagrunt-studio/providers.json") {
		t.Fatalf("expected collapsed providers.json path in modal HTML, got: %s", modalBody)
	}
	if strings.Contains(modalBody, "providers.env") {
		t.Fatalf("stale providers.env reference found in modal HTML")
	}

	// Make providers.json a symlink so Set() fails with a storage error; verify no raw OS path leaks.
	symTarget := filepath.Join(t.TempDir(), "other.json")
	if err := os.Symlink(symTarget, filepath.Join(secretsDir, "providers.json")); err != nil {
		t.Fatalf("create symlink: %v", err)
	}
	saveReq := httptest.NewRequest(http.MethodPost, testOrigin+"/settings/keys/gemini", strings.NewReader("value=AIzaSySuperSecret5678"))
	saveReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	saveReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	saveReq.AddCookie(csrfCookie)
	saveRec := httptest.NewRecorder()
	srv.ServeHTTP(saveRec, saveReq)
	if saveRec.Code == http.StatusOK {
		t.Fatalf("expected error saving key over symlink, got 200")
	}
	if strings.Contains(saveRec.Body.String(), fakeHome) || strings.Contains(saveRec.Header().Get("HX-Trigger"), fakeHome) {
		t.Fatalf("raw OS path leaked on save error! body=%q trigger=%q", saveRec.Body.String(), saveRec.Header().Get("HX-Trigger"))
	}
}

func TestHardeningHeadersHTMXConfigAutocompleteAndContentDisposition(t *testing.T) {
	fw := &fakeWorker{
		exportFilename:    "bad\"name\r\n.csv",
		pdfExportFilename: "inv\"evil\n.md",
	}
	cfg := config.Config{
		Host:            "127.0.0.1",
		Port:            3000,
		TrustHTTPSProxy: true,
		DataDir:         t.TempDir(),
		SecretsDir:      t.TempDir(),
		MaxUploadBytes:  10 * 1024 * 1024,
		QueryTimeout:    5 * time.Second,
		IngestTimeout:   10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))

	// TrustHTTPSProxy sets Secure cookie on X-Forwarded-Proto: https and page has hardened htmx-config.
	homeReq := httptest.NewRequest(http.MethodGet, testOrigin+"/", nil)
	homeReq.Header.Set("X-Forwarded-Proto", "https")
	homeRec := httptest.NewRecorder()
	srv.ServeHTTP(homeRec, homeReq)
	if homeRec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", homeRec.Code)
	}
	csrfCookie := homeRec.Result().Cookies()[0]
	if !csrfCookie.Secure {
		t.Fatal("expected Secure=true on studio_csrf when TrustHTTPSProxy=true and X-Forwarded-Proto=https")
	}
	homeBody := homeRec.Body.String()
	if !strings.Contains(homeBody, `"allowScriptTags":false,"historyCacheSize":0`) {
		t.Fatalf("expected hardened htmx-config meta tag in layout HTML")
	}

	// PDF Rationalize tab uses autocomplete="new-password" on inline API key inputs.
	ratTabRec := httptest.NewRecorder()
	srv.ServeHTTP(ratTabRec, httptest.NewRequest(http.MethodGet, testOrigin+"/pdf/11111111111111111111111111111111/select?tab=rationalize", nil))
	if ratTabRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from rationalize tab, got %d", ratTabRec.Code)
	}
	ratTabBody := ratTabRec.Body.String()
	if strings.Contains(ratTabBody, `autocomplete="off"`) {
		t.Fatalf("expected autocomplete=\"new-password\" instead of autocomplete=\"off\" in rationalize tab")
	}
	if strings.Count(ratTabBody, `autocomplete="new-password"`) < 2 {
		t.Fatalf("expected at least two autocomplete=\"new-password\" inputs in rationalize tab")
	}

	// Export Content-Disposition strips quotes/control chars and formats via mime.FormatMediaType.
	expForm := url.Values{
		"csrf_token": {csrfCookie.Value},
		"sql":        {"SELECT 1"},
		"format":     {"csv"},
		"filename":   {"sales"},
	}
	expReq := httptest.NewRequest(http.MethodPost, testOrigin+"/export", strings.NewReader(expForm.Encode()))
	expReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	expReq.AddCookie(csrfCookie)
	expRec := httptest.NewRecorder()
	srv.ServeHTTP(expRec, expReq)
	if expRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /export, got %d", expRec.Code)
	}
	cd := expRec.Header().Get("Content-Disposition")
	if strings.ContainsAny(cd, "\r\n") || !strings.Contains(cd, "badname.csv") {
		t.Fatalf("unexpected Content-Disposition on /export: %q", cd)
	}

	// PDF export Content-Disposition also uses safe mime formatting.
	pdfExpRec := httptest.NewRecorder()
	srv.ServeHTTP(pdfExpRec, httptest.NewRequest(http.MethodGet, testOrigin+"/pdf/11111111111111111111111111111111/export?format=markdown", nil))
	if pdfExpRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /pdf/{id}/export, got %d", pdfExpRec.Code)
	}
	pdfCD := pdfExpRec.Header().Get("Content-Disposition")
	if strings.ContainsAny(pdfCD, "\r\n") || !strings.Contains(pdfCD, "invevil.md") {
		t.Fatalf("unexpected Content-Disposition on /pdf/{id}/export: %q", pdfCD)
	}
}

func TestPDFRationalizeTabRendersPresetsWithoutScriptTags(t *testing.T) {
	srv, _ := newTestServer()
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/pdf/11111111111111111111111111111111/select?tab=rationalize", nil))

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from rationalize tab, got %d: %s", rec.Code, rec.Body.String())
	}
	body := rec.Body.String()
	// HTMX allowScriptTags:false strips every <script> tag from swapped fragments.
	if strings.Contains(strings.ToLower(body), "<script") {
		t.Fatalf("expected zero <script> tags in HTMX rationalize fragment")
	}
	rawPresets := extractHiddenJSONData(t, body, "pdf-presets-data")
	var presets []struct {
		ID         string `json:"id"`
		Label      string `json:"label"`
		SchemaName string `json:"schema_name"`
		Fields     []any  `json:"fields"`
	}
	if err := json.Unmarshal(rawPresets, &presets); err != nil {
		t.Fatalf("failed to parse #pdf-presets-data JSON: %v (raw=%q)", err, string(rawPresets))
	}
	ids := make(map[string]bool, len(presets))
	for _, p := range presets {
		ids[p.ID] = true
		if len(p.Fields) == 0 {
			t.Fatalf("expected non-empty fields for preset %q", p.ID)
		}
	}
	for _, required := range []string{"custom", "invoice"} {
		if !ids[required] {
			t.Fatalf("expected preset %q in #pdf-presets-data, got ids=%v", required, ids)
		}
	}
}

func TestImportPreviewReflectsNormalizeColumnsCheckbox(t *testing.T) {
	fw := &fakeWorker{
		stagedColumns:           []string{"First Name", "Total <Amount> ($)"},
		stagedColumnsNormalized: []string{"first_name", "total_amount"},
	}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        t.TempDir(),
		SecretsDir:     t.TempDir(),
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	// 1. Initial POST /datasets/stage has normalize_0 checked by default, so normalized columns are shown
	//    and the normalize checkbox triggers /datasets/staged/{id}/preview on change.
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	part, _ := mw.CreateFormFile("files", "sales.csv")
	_, _ = part.Write([]byte("First Name,Total <Amount> ($)\nAlice,100\n"))
	_ = mw.Close()

	stageReq := httptest.NewRequest(http.MethodPost, testOrigin+"/datasets/stage", &buf)
	stageReq.Header.Set("Content-Type", mw.FormDataContentType())
	stageReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	stageReq.AddCookie(csrfCookie)
	stageRec := httptest.NewRecorder()
	srv.ServeHTTP(stageRec, stageReq)
	if stageRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /datasets/stage, got %d: %s", stageRec.Code, stageRec.Body.String())
	}
	stageBody := stageRec.Body.String()
	if !strings.Contains(stageBody, ">first_name</th>") || !strings.Contains(stageBody, ">total_amount</th>") {
		t.Fatalf("expected normalized column headers on initial stage preview (normalize checked by default), got: %s", stageBody)
	}
	if strings.Contains(stageBody, ">First Name</th>") {
		t.Fatalf("did not expect unnormalized header when normalize_0 is checked by default")
	}
	normInputRe := regexp.MustCompile(`<input[^>]*name="normalize_0"[^>]*>`)
	normTag := normInputRe.FindString(stageBody)
	if normTag == "" {
		t.Fatalf("missing normalize_0 checkbox in staged preview HTML")
	}
	if !strings.Contains(normTag, `hx-post="/datasets/staged/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/preview"`) ||
		!strings.Contains(normTag, `hx-target="#staged-table-0"`) {
		t.Fatalf("normalize_0 checkbox must trigger HTMX preview swap, got tag: %s", normTag)
	}

	postPreview := func(form url.Values) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, testOrigin+"/datasets/staged/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/preview", strings.NewReader(form.Encode()))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec
	}

	// 2. Preview with normalize_0=true renders normalized column names.
	normRec := postPreview(url.Values{
		"idx":          {"0"},
		"skip_rows_0":  {"0"},
		"has_header_0": {"true"},
		"normalize_0":  {"true"},
	})
	if normRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from normalized preview, got %d", normRec.Code)
	}
	normBody := normRec.Body.String()
	if !strings.Contains(normBody, ">first_name</th>") || !strings.Contains(normBody, ">total_amount</th>") {
		t.Fatalf("expected normalized headers when normalize_0=true, got: %s", normBody)
	}
	if strings.Contains(normBody, ">First Name</th>") {
		t.Fatalf("did not expect original headers when normalize_0=true, got: %s", normBody)
	}
	if !fw.lastPreviewReq.HasHeader {
		t.Fatalf("expected HasHeader=true when has_header_0=true")
	}

	// 3. Preview with normalize_0 unchecked (omitted) renders HTML-escaped original column names.
	origRec := postPreview(url.Values{
		"idx":          {"0"},
		"skip_rows_0":  {"0"},
		"has_header_0": {"true"},
	})
	if origRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from unnormalized preview, got %d", origRec.Code)
	}
	origBody := origRec.Body.String()
	if !strings.Contains(origBody, ">First Name</th>") || !strings.Contains(origBody, ">Total &lt;Amount&gt; ($)</th>") {
		t.Fatalf("expected escaped original headers when normalize_0 is unchecked, got: %s", origBody)
	}
	if strings.Contains(origBody, "<Amount>") {
		t.Fatalf("untrusted column header was NOT HTML-escaped!")
	}
	if strings.Contains(origBody, ">first_name</th>") {
		t.Fatalf("did not expect normalized headers when normalize_0 is unchecked, got: %s", origBody)
	}

	// 4. Parquet-style preview (no skip_rows_0 or has_header_0 inputs) defaults HasHeader=true
	//    and still respects normalize_0 toggle.
	pqRec := postPreview(url.Values{
		"idx":         {"0"},
		"normalize_0": {"true"},
	})
	if pqRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from parquet-style preview, got %d", pqRec.Code)
	}
	if !fw.lastPreviewReq.HasHeader {
		t.Fatalf("expected HasHeader=true when skip_rows_0 is absent (parquet)")
	}
	if !strings.Contains(pqRec.Body.String(), ">first_name</th>") {
		t.Fatalf("expected normalized headers for parquet preview, got: %s", pqRec.Body.String())
	}

	// 5. Fallback: if worker returns empty ColumnsNormalized, preview still renders original columns.
	fw.stagedColumnsNormalized = []string{}
	fbRec := postPreview(url.Values{
		"idx":          {"0"},
		"skip_rows_0":  {"0"},
		"has_header_0": {"true"},
		"normalize_0":  {"true"},
	})
	if fbRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from fallback preview, got %d", fbRec.Code)
	}
	if !strings.Contains(fbRec.Body.String(), ">First Name</th>") {
		t.Fatalf("expected fallback to original columns when ColumnsNormalized is empty, got: %s", fbRec.Body.String())
	}
}

type fakeMarimo struct {
	started    int
	restarted  int
	proxyCalls int
	lastPath   string
}

func (m *fakeMarimo) EnsureStarted(_ context.Context) error {
	m.started++
	return nil
}

func (m *fakeMarimo) Restart(_ context.Context) error {
	m.restarted++
	return nil
}

func (m *fakeMarimo) Stop() {}

func (m *fakeMarimo) Status() string { return "running" }

func (m *fakeMarimo) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		m.proxyCalls++
		m.lastPath = r.URL.Path
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("<html>marimo-ok</html>"))
	})
}

func TestNotebooksWorkspaceSyncOpenRestartAndProxy(t *testing.T) {
	notebooksDir := t.TempDir()
	_ = os.Chmod(notebooksDir, 0o700)
	dataDir := t.TempDir()
	_ = os.Chmod(dataDir, 0o700)

	fw := &fakeWorker{
		datasets: []worker.Dataset{{
			ID:         "ds1",
			Name:       "raw_sales_data.csv",
			SourceType: "csv",
			Table:      "session.imported.raw_sales_data",
			ShortTable: "imported.raw_sales_data",
			Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}},
			RowCount:   10,
			SchemaName: "imported",
		}},
	}
	fm := &fakeMarimo{}
	cfg := config.Config{
		Host:                 "127.0.0.1",
		Port:                 3000,
		DataDir:              dataDir,
		NotebooksDir:         notebooksDir,
		MarimoEnabled:        true,
		MarimoStartupTimeout: 5 * time.Second,
		MaxUploadBytes:       10 * 1024 * 1024,
		QueryTimeout:         5 * time.Second,
		IngestTimeout:        10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)), web.WithMarimo(fm))

	// 1. GET / includes #notebooks-shell and Notebooks nav button.
	homeRec := httptest.NewRecorder()
	srv.ServeHTTP(homeRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	if homeRec.Code != http.StatusOK {
		t.Fatalf("GET / expected 200, got %d", homeRec.Code)
	}
	homeBody := homeRec.Body.String()
	if !strings.Contains(homeBody, `id="notebooks-shell"`) || !strings.Contains(homeBody, `hx-get="/workspace/notebooks"`) {
		t.Fatalf("GET / missing notebooks shell or nav button")
	}
	csrfCookie := homeRec.Result().Cookies()[0]

	// 2. GET /workspace/notebooks seeds welcome_studio.py, starts marimo, emits studio:show-notebooks pointing to welcome_studio.py + OOB rail.
	nbRec := httptest.NewRecorder()
	nbReq := httptest.NewRequest(http.MethodGet, testOrigin+"/workspace/notebooks", nil)
	nbReq.AddCookie(csrfCookie)
	srv.ServeHTTP(nbRec, nbReq)
	if nbRec.Code != http.StatusOK {
		t.Fatalf("GET /workspace/notebooks expected 200, got %d", nbRec.Code)
	}
	if fm.started != 1 {
		t.Fatalf("expected EnsureStarted called once, got %d", fm.started)
	}
	if trig := nbRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "studio:show-notebooks") || !strings.Contains(trig, "/notebooks/?file=welcome_studio.py") || !strings.Contains(trig, `"navigate":false`) {
		t.Fatalf("expected studio:show-notebooks trigger with welcome_studio.py and navigate:false, got %q", trig)
	}
	if body := nbRec.Body.String(); !strings.Contains(body, `id="notebooks-rail"`) || !strings.Contains(body, "welcome_studio.py") {
		t.Fatalf("expected OOB #notebooks-rail containing welcome_studio.py, got: %s", body)
	}
	if _, err := os.Stat(filepath.Join(notebooksDir, "welcome_studio.py")); err != nil {
		t.Fatalf("expected welcome_studio.py seeded: %v", err)
	}

	// 3. POST /notebooks-control/sync-datasets enforces CSRF and refreshes OOB rail.
	noCSRF := httptest.NewRecorder()
	srv.ServeHTTP(noCSRF, httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/sync-datasets", nil))
	if noCSRF.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF on sync-datasets, got %d", noCSRF.Code)
	}
	syncReq := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/sync-datasets", nil)
	syncReq.AddCookie(csrfCookie)
	syncReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	syncRec := httptest.NewRecorder()
	srv.ServeHTTP(syncRec, syncReq)
	if syncRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on sync-datasets, got %d", syncRec.Code)
	}
	if trig := syncRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "Synced 1 table") {
		t.Fatalf("expected sync toast trigger, got %q", trig)
	}
	if body := syncRec.Body.String(); !strings.Contains(body, `id="notebooks-rail"`) || !strings.Contains(body, "imported.raw_sales_data") {
		t.Fatalf("expected OOB #notebooks-rail with synced table, got: %s", body)
	}

	// 4. POST /notebooks-control/open-sql writes a studio_query_*.py notebook and triggers URL with ?file=.
	form := url.Values{"sql": {"SELECT * FROM imported.raw_sales_data"}}
	openReq := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/open-sql", strings.NewReader(form.Encode()))
	openReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	openReq.AddCookie(csrfCookie)
	openReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	openRec := httptest.NewRecorder()
	srv.ServeHTTP(openRec, openReq)
	if openRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on open-sql, got %d", openRec.Code)
	}
	if trig := openRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "/notebooks/?file=studio_query_") || !strings.Contains(trig, `"navigate":true`) {
		t.Fatalf("expected studio_query_ URL trigger with navigate:true, got %q", trig)
	}
	if body := openRec.Body.String(); !strings.Contains(body, `id="notebooks-rail"`) {
		t.Fatalf("expected OOB #notebooks-rail in open-sql response")
	}
	matches, _ := filepath.Glob(filepath.Join(notebooksDir, "studio_query_*.py"))
	if len(matches) != 1 {
		t.Fatalf("expected 1 studio_query_*.py file, got %v", matches)
	}

	// 5. POST /notebooks-control/restart restarts marimo and emits reload trigger with keepCurrent:true.
	restartReq := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/restart", nil)
	restartReq.AddCookie(csrfCookie)
	restartReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	restartRec := httptest.NewRecorder()
	srv.ServeHTTP(restartRec, restartReq)
	if restartRec.Code != http.StatusOK || fm.restarted != 1 {
		t.Fatalf("restart failed: code=%d restarted=%d", restartRec.Code, fm.restarted)
	}
	if trig := restartRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "studio:reload-notebooks") || !strings.Contains(trig, `"keepCurrent":true`) {
		t.Fatalf("expected studio:reload-notebooks keepCurrent trigger, got %q", trig)
	}

	// 6. /notebooks redirects to /notebooks/, and /notebooks/ delegates to marimo proxy handler.
	redirRec := httptest.NewRecorder()
	srv.ServeHTTP(redirRec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks", nil))
	if redirRec.Code != http.StatusTemporaryRedirect || redirRec.Header().Get("Location") != "/notebooks/" {
		t.Fatalf("expected 307 redirect /notebooks -> /notebooks/, got %d loc=%q", redirRec.Code, redirRec.Header().Get("Location"))
	}
	proxyRec := httptest.NewRecorder()
	proxyReq := httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks/", nil)
	proxyReq.AddCookie(csrfCookie)
	srv.ServeHTTP(proxyRec, proxyReq)
	if proxyRec.Code != http.StatusOK || fm.proxyCalls != 1 || fm.lastPath != "/notebooks/" {
		t.Fatalf("unexpected proxy result: code=%d calls=%d path=%q", proxyRec.Code, fm.proxyCalls, fm.lastPath)
	}
	if xfo := proxyRec.Header().Get("X-Frame-Options"); xfo != "SAMEORIGIN" {
		t.Fatalf("expected SAMEORIGIN on /notebooks/, got %q", xfo)
	}

	// 7. Switching back to tabular emits studio:hide-notebooks.
	tabRec := httptest.NewRecorder()
	srv.ServeHTTP(tabRec, httptest.NewRequest(http.MethodGet, testOrigin+"/workspace/tabular", nil))
	if tabRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on /workspace/tabular, got %d", tabRec.Code)
	}
	if trig := tabRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "studio:hide-notebooks") {
		t.Fatalf("expected studio:hide-notebooks trigger, got %q", trig)
	}
}

func TestNotebooksCreateSelectDeleteAndValidation(t *testing.T) {
	notebooksDir := t.TempDir()
	_ = os.Chmod(notebooksDir, 0o700)
	dataDir := t.TempDir()
	_ = os.Chmod(dataDir, 0o700)

	fw := &fakeWorker{
		datasets: []worker.Dataset{{
			ID:         "ds1",
			Name:       "raw_sales_data.csv",
			SourceType: "csv",
			Table:      "session.imported.raw_sales_data",
			ShortTable: "imported.raw_sales_data",
			Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}},
			RowCount:   10,
			SchemaName: "imported",
		}},
	}
	fm := &fakeMarimo{}
	cfg := config.Config{
		Host:                 "127.0.0.1",
		Port:                 3000,
		DataDir:              dataDir,
		NotebooksDir:         notebooksDir,
		MarimoEnabled:        true,
		MarimoStartupTimeout: 5 * time.Second,
		MaxUploadBytes:       10 * 1024 * 1024,
		QueryTimeout:         5 * time.Second,
		IngestTimeout:        10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)), web.WithMarimo(fm))

	homeRec := httptest.NewRecorder()
	srv.ServeHTTP(homeRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	csrfCookie := homeRec.Result().Cookies()[0]

	// 1. POST /notebooks-control/create requires CSRF.
	noCSRF := httptest.NewRecorder()
	srv.ServeHTTP(noCSRF, httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/create", strings.NewReader("name=a")))
	if noCSRF.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF on create, got %d", noCSRF.Code)
	}

	// 2. Create a notebook with unsanitized spacing/no extension -> sanitized to demo_analysis.py (0600).
	createForm := url.Values{"name": {"demo analysis"}}
	createReq := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/create", strings.NewReader(createForm.Encode()))
	createReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	createReq.AddCookie(csrfCookie)
	createReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	createRec := httptest.NewRecorder()
	srv.ServeHTTP(createRec, createReq)
	if createRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on create, got %d body=%s", createRec.Code, createRec.Body.String())
	}
	if trig := createRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "/notebooks/?file=demo_analysis.py") || !strings.Contains(trig, `"navigate":true`) {
		t.Fatalf("unexpected create HX-Trigger: %q", trig)
	}
	if body := createRec.Body.String(); !strings.Contains(body, `id="notebooks-rail"`) || !strings.Contains(body, "demo_analysis.py") {
		t.Fatalf("expected OOB rail with demo_analysis.py")
	}
	createdPath := filepath.Join(notebooksDir, "demo_analysis.py")
	info, err := os.Stat(createdPath)
	if err != nil {
		t.Fatalf("expected created notebook at %s: %v", createdPath, err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Fatalf("expected 0600 mode, got %o", mode)
	}

	// 3. Duplicate create returns 409 Conflict.
	dupReq := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/create", strings.NewReader(url.Values{"name": {"demo_analysis.py"}}.Encode()))
	dupReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	dupReq.AddCookie(csrfCookie)
	dupReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	dupRec := httptest.NewRecorder()
	srv.ServeHTTP(dupRec, dupReq)
	if dupRec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on duplicate create, got %d", dupRec.Code)
	}

	// 4. Create a second notebook so delete switches active file to it.
	create2Req := httptest.NewRequest(http.MethodPost, testOrigin+"/notebooks-control/create", strings.NewReader(url.Values{"name": {"second.py"}}.Encode()))
	create2Req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	create2Req.AddCookie(csrfCookie)
	create2Req.Header.Set("X-CSRF-Token", csrfCookie.Value)
	create2Rec := httptest.NewRecorder()
	srv.ServeHTTP(create2Rec, create2Req)
	if create2Rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on second create, got %d", create2Rec.Code)
	}

	// 5. Select validation: traversal/hidden/slashes -> 400, missing -> 404, valid -> 200.
	for _, bad := range []string{"../etc/passwd", "foo/bar.py", ".hidden.py", "bad"} {
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/select?file="+url.QueryEscape(bad), nil))
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 for invalid select %q, got %d", bad, rec.Code)
		}
	}
	missRec := httptest.NewRecorder()
	srv.ServeHTTP(missRec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/select?file=missing.py", nil))
	if missRec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for missing notebook, got %d", missRec.Code)
	}
	selRec := httptest.NewRecorder()
	srv.ServeHTTP(selRec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/select?file=demo_analysis.py", nil))
	if selRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for valid select, got %d", selRec.Code)
	}
	if trig := selRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "/notebooks/?file=demo_analysis.py") || !strings.Contains(trig, `"navigate":true`) {
		t.Fatalf("unexpected select HX-Trigger: %q", trig)
	}

	// 6. DELETE requires CSRF, rejects invalid names, deletes valid file and switches active notebook.
	delNoCSRF := httptest.NewRecorder()
	srv.ServeHTTP(delNoCSRF, httptest.NewRequest(http.MethodDelete, testOrigin+"/notebooks-control/files/demo_analysis.py", nil))
	if delNoCSRF.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF on delete, got %d", delNoCSRF.Code)
	}
	delBadReq := httptest.NewRequest(http.MethodDelete, testOrigin+"/notebooks-control/files/.hidden.py", nil)
	delBadReq.AddCookie(csrfCookie)
	delBadReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	delBadRec := httptest.NewRecorder()
	srv.ServeHTTP(delBadRec, delBadReq)
	if delBadRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid delete name, got %d", delBadRec.Code)
	}
	delReq := httptest.NewRequest(http.MethodDelete, testOrigin+"/notebooks-control/files/demo_analysis.py", nil)
	delReq.AddCookie(csrfCookie)
	delReq.Header.Set("X-CSRF-Token", csrfCookie.Value)
	delRec := httptest.NewRecorder()
	srv.ServeHTTP(delRec, delReq)
	if delRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on delete, got %d", delRec.Code)
	}
	if _, err := os.Stat(createdPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected demo_analysis.py deleted, err=%v", err)
	}
	if trig := delRec.Header().Get("HX-Trigger"); !strings.Contains(trig, "/notebooks/?file=second.py") || !strings.Contains(trig, `"navigate":true`) {
		t.Fatalf("expected delete to switch active notebook to second.py, got %q", trig)
	}
	if body := delRec.Body.String(); !strings.Contains(body, `id="notebooks-rail"`) || !strings.Contains(body, "second.py") {
		t.Fatalf("expected OOB rail with remaining second.py")
	}
}

func TestNotebookSyncOnMutations(t *testing.T) {
	newMutationServer := func(marimoEnabled bool) (*web.Server, *fakeWorker, *http.Cookie) {
		notebooksDir := t.TempDir()
		_ = os.Chmod(notebooksDir, 0o700)
		dataDir := t.TempDir()
		_ = os.Chmod(dataDir, 0o700)

		fw := &fakeWorker{
			datasets: []worker.Dataset{{
				ID:         "ds1",
				Name:       "raw_sales_data.csv",
				SourceType: "csv",
				Table:      "session.imported.raw_sales_data",
				ShortTable: "imported.raw_sales_data",
				Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}, {Name: "sku", Type: "VARCHAR"}},
				RowCount:   1,
				SchemaName: "imported",
			}},
		}
		cfg := config.Config{
			Host:                 "127.0.0.1",
			Port:                 3000,
			DataDir:              dataDir,
			NotebooksDir:         notebooksDir,
			MarimoEnabled:        marimoEnabled,
			MarimoStartupTimeout: 5 * time.Second,
			MaxUploadBytes:       10 * 1024 * 1024,
			QueryTimeout:         5 * time.Second,
			IngestTimeout:        10 * time.Second,
		}
		var opts []web.ServerOption
		if marimoEnabled {
			opts = append(opts, web.WithMarimo(&fakeMarimo{}))
		}
		srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)), opts...)
		homeRec := httptest.NewRecorder()
		srv.ServeHTTP(homeRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
		if homeRec.Code != http.StatusOK {
			t.Fatalf("GET / expected 200, got %d", homeRec.Code)
		}
		return srv, fw, homeRec.Result().Cookies()[0]
	}

	cases := []struct {
		name      string
		method    string
		path      string
		form      url.Values
		wantSyncs int
	}{
		{
			name:   "confirm_import",
			method: http.MethodPost,
			path:   "/datasets/confirm",
			form: url.Values{
				"staged_id":    {"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
				"filename":     {"sales.csv"},
				"skip_rows_0":  {"0"},
				"has_header_0": {"true"},
				"normalize_0":  {"true"},
			},
			wantSyncs: 1,
		},
		{
			name:      "delete_dataset",
			method:    http.MethodDelete,
			path:      "/datasets/ds1",
			wantSyncs: 1,
		},
		{
			name:   "cast_column",
			method: http.MethodPost,
			path:   "/datasets/ds1/cast",
			form: url.Values{
				"column": {"id"},
				"type":   {"BIGINT"},
			},
			wantSyncs: 1,
		},
		{
			name:      "session_reset",
			method:    http.MethodPost,
			path:      "/session/reset",
			wantSyncs: 1,
		},
		{
			name:   "query_run_materialized",
			method: http.MethodPost,
			path:   "/query/run",
			form: url.Values{
				"sql":            {"SELECT * FROM imported.raw_sales_data"},
				"materialize_as": {"sales_copy"},
			},
			wantSyncs: 1,
		},
		{
			name:   "query_run_plain",
			method: http.MethodPost,
			path:   "/query/run",
			form: url.Values{
				"sql": {"SELECT * FROM imported.raw_sales_data"},
			},
			wantSyncs: 0,
		},
	}

	send := func(srv *web.Server, csrfCookie *http.Cookie, method, path string, form url.Values) *httptest.ResponseRecorder {
		var body io.Reader
		if form != nil {
			body = strings.NewReader(form.Encode())
		}
		req := httptest.NewRequest(method, testOrigin+path, body)
		if form != nil {
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, req)
		return rec
	}

	t.Run("marimo_enabled", func(t *testing.T) {
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				srv, fw, csrfCookie := newMutationServer(true)
				rec := send(srv, csrfCookie, tc.method, tc.path, tc.form)
				if rec.Code != http.StatusOK {
					t.Fatalf("%s %s expected 200, got %d: %s", tc.method, tc.path, rec.Code, rec.Body.String())
				}
				if fw.syncParquetCalls != tc.wantSyncs {
					t.Fatalf("expected SyncDatasetsParquet calls=%d, got %d", tc.wantSyncs, fw.syncParquetCalls)
				}
				if strings.Contains(rec.Body.String(), `id="notebooks-rail"`) {
					t.Fatalf("non-notebook handler %s %s must not swap #notebooks-rail OOB", tc.method, tc.path)
				}
			})
		}
	})

	t.Run("marimo_disabled", func(t *testing.T) {
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				srv, fw, csrfCookie := newMutationServer(false)
				rec := send(srv, csrfCookie, tc.method, tc.path, tc.form)
				if rec.Code != http.StatusOK {
					t.Fatalf("%s %s expected 200, got %d: %s", tc.method, tc.path, rec.Code, rec.Body.String())
				}
				if fw.syncParquetCalls != 0 {
					t.Fatalf("expected SyncDatasetsParquet calls=0 when marimo is disabled, got %d", fw.syncParquetCalls)
				}
			})
		}
	})
}

func newChunkedTestServer(t *testing.T, maxUploadBytes int64) (*web.Server, *fakeWorker, *http.Cookie, string) {
	t.Helper()
	dataDir := t.TempDir()
	fw := &fakeWorker{}
	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           3000,
		DataDir:        dataDir,
		SecretsDir:     t.TempDir(),
		MaxUploadBytes: maxUploadBytes,
		QueryTimeout:   5 * time.Second,
		IngestTimeout:  10 * time.Second,
	}
	srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	initRec := httptest.NewRecorder()
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, testOrigin+"/", nil))
	if initRec.Code != http.StatusOK {
		t.Fatalf("GET / expected 200, got %d", initRec.Code)
	}
	return srv, fw, initRec.Result().Cookies()[0], dataDir
}

func postJSON(srv *web.Server, csrfCookie *http.Cookie, path string, payload any) *httptest.ResponseRecorder {
	body, _ := json.Marshal(payload)
	req := httptest.NewRequest(http.MethodPost, testOrigin+path, bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	if csrfCookie != nil {
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
	}
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	return rec
}

func postChunk(srv *web.Server, csrfCookie *http.Cookie, uploadID string, offset int64, data []byte) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, testOrigin+"/datasets/upload/"+uploadID+"/chunk", bytes.NewReader(data))
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("X-Chunk-Offset", strconv.FormatInt(offset, 10))
	if csrfCookie != nil {
		req.Header.Set("X-CSRF-Token", csrfCookie.Value)
		req.AddCookie(csrfCookie)
	}
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	return rec
}

func TestChunkedDatasetUploadFlow(t *testing.T) {
	srv, fw, csrfCookie, dataDir := newChunkedTestServer(t, 20*1024*1024)

	chunk1 := []byte("id,name\n1,alpha\n2,beta\n")
	chunk2 := []byte("3,gamma\n4,delta\n")
	full := append(append([]byte{}, chunk1...), chunk2...)

	initRec := postJSON(srv, csrfCookie, "/datasets/upload/init", map[string]any{
		"filename": "sales.csv",
		"size":     len(full),
	})
	if initRec.Code != http.StatusOK {
		t.Fatalf("POST /datasets/upload/init expected 200, got %d: %s", initRec.Code, initRec.Body.String())
	}
	var initResp struct {
		UploadID  string `json:"upload_id"`
		ChunkSize int64  `json:"chunk_size"`
	}
	if err := json.Unmarshal(initRec.Body.Bytes(), &initResp); err != nil {
		t.Fatalf("invalid init JSON: %v (body=%q)", err, initRec.Body.String())
	}
	if !regexp.MustCompile(`^[0-9a-f]{32}$`).MatchString(initResp.UploadID) {
		t.Fatalf("upload_id %q is not 32 lowercase hex chars", initResp.UploadID)
	}
	if initResp.ChunkSize != 8388608 {
		t.Fatalf("chunk_size = %d, want 8388608", initResp.ChunkSize)
	}

	c1Rec := postChunk(srv, csrfCookie, initResp.UploadID, 0, chunk1)
	if c1Rec.Code != http.StatusOK {
		t.Fatalf("chunk 1 expected 200, got %d: %s", c1Rec.Code, c1Rec.Body.String())
	}
	var c1Resp struct {
		Received int64 `json:"received"`
	}
	if err := json.Unmarshal(c1Rec.Body.Bytes(), &c1Resp); err != nil {
		t.Fatalf("invalid chunk 1 JSON: %v (body=%q)", err, c1Rec.Body.String())
	}
	if c1Resp.Received != int64(len(chunk1)) {
		t.Fatalf("chunk 1 received = %d, want %d", c1Resp.Received, len(chunk1))
	}

	c2Rec := postChunk(srv, csrfCookie, initResp.UploadID, int64(len(chunk1)), chunk2)
	if c2Rec.Code != http.StatusOK {
		t.Fatalf("chunk 2 expected 200, got %d: %s", c2Rec.Code, c2Rec.Body.String())
	}
	var c2Resp struct {
		Received int64 `json:"received"`
	}
	if err := json.Unmarshal(c2Rec.Body.Bytes(), &c2Resp); err != nil {
		t.Fatalf("invalid chunk 2 JSON: %v (body=%q)", err, c2Rec.Body.String())
	}
	if c2Resp.Received != int64(len(full)) {
		t.Fatalf("chunk 2 received = %d, want %d", c2Resp.Received, len(full))
	}

	completeRec := postJSON(srv, csrfCookie, "/datasets/upload/complete", map[string]any{
		"upload_ids": []string{initResp.UploadID},
	})
	if completeRec.Code != http.StatusOK {
		t.Fatalf("POST /datasets/upload/complete expected 200, got %d: %s", completeRec.Code, completeRec.Body.String())
	}
	completeBody := completeRec.Body.String()
	if !strings.Contains(completeBody, "Import into DuckDB") {
		t.Fatalf("expected ImportStagedPreview markup containing %q, got: %s", "Import into DuckDB", completeBody)
	}
	if !strings.Contains(completeBody, "sales.csv") {
		t.Fatalf("expected filename sales.csv in complete HTML, got: %s", completeBody)
	}

	gotBytes, ok := fw.stagedFiles["sales.csv"]
	if !ok {
		t.Fatalf("expected fakeWorker.StageFiles to receive sales.csv, got keys=%v", fw.stagedFiles)
	}
	if !bytes.Equal(gotBytes, full) {
		t.Fatalf("staged bytes mismatch: got %q, want %q", string(gotBytes), string(full))
	}

	partFiles, err := filepath.Glob(filepath.Join(dataDir, "chunked_uploads", "*.part"))
	if err != nil {
		t.Fatalf("glob chunked_uploads: %v", err)
	}
	if len(partFiles) != 0 {
		t.Fatalf("expected zero remaining .part files in chunked_uploads, got %v", partFiles)
	}
}

func TestChunkedDatasetUploadRejectsInvalidInputs(t *testing.T) {
	const maxUpload = 1024
	srv, _, csrfCookie, _ := newChunkedTestServer(t, maxUpload)

	// Missing CSRF on init -> 403.
	noCSRFRec := postJSON(srv, nil, "/datasets/upload/init", map[string]any{
		"filename": "sales.csv",
		"size":     10,
	})
	if noCSRFRec.Code != http.StatusForbidden {
		t.Fatalf("missing CSRF on init: expected 403, got %d", noCSRFRec.Code)
	}

	// Unsupported extension, zero size, negative size, oversized -> 400.
	badInits := []struct {
		name string
		file string
		size int64
	}{
		{"unsupported extension", "evil.exe", 10},
		{"zero size", "sales.csv", 0},
		{"negative size", "sales.csv", -5},
		{"exceeds max upload", "sales.csv", maxUpload + 1},
	}
	for _, tc := range badInits {
		rec := postJSON(srv, csrfCookie, "/datasets/upload/init", map[string]any{
			"filename": tc.file,
			"size":     tc.size,
		})
		if rec.Code != http.StatusBadRequest {
			t.Errorf("init %s: expected 400, got %d (body=%s)", tc.name, rec.Code, rec.Body.String())
		}
	}

	// Invalid upload ID on chunk -> 400.
	badIDRec := postChunk(srv, csrfCookie, "not-a-valid-id", 0, []byte("a,b\n"))
	if badIDRec.Code != http.StatusBadRequest {
		t.Fatalf("invalid upload ID on chunk: expected 400, got %d (body=%s)", badIDRec.Code, badIDRec.Body.String())
	}

	// Create valid upload for offset/empty/incomplete checks.
	initRec := postJSON(srv, csrfCookie, "/datasets/upload/init", map[string]any{
		"filename": "partial.csv",
		"size":     64,
	})
	if initRec.Code != http.StatusOK {
		t.Fatalf("valid init expected 200, got %d: %s", initRec.Code, initRec.Body.String())
	}
	var initResp struct {
		UploadID string `json:"upload_id"`
	}
	if err := json.Unmarshal(initRec.Body.Bytes(), &initResp); err != nil {
		t.Fatalf("invalid init JSON: %v", err)
	}

	// Mismatched X-Chunk-Offset -> 400.
	badOffsetRec := postChunk(srv, csrfCookie, initResp.UploadID, 5, []byte("a,b\n"))
	if badOffsetRec.Code != http.StatusBadRequest {
		t.Fatalf("mismatched offset: expected 400, got %d (body=%s)", badOffsetRec.Code, badOffsetRec.Body.String())
	}

	// Empty chunk -> 400.
	emptyChunkRec := postChunk(srv, csrfCookie, initResp.UploadID, 0, nil)
	if emptyChunkRec.Code != http.StatusBadRequest {
		t.Fatalf("empty chunk: expected 400, got %d (body=%s)", emptyChunkRec.Code, emptyChunkRec.Body.String())
	}

	// Complete before all bytes received -> 400.
	partRec := postChunk(srv, csrfCookie, initResp.UploadID, 0, []byte("a,b\n1,2\n"))
	if partRec.Code != http.StatusOK {
		t.Fatalf("partial valid chunk expected 200, got %d: %s", partRec.Code, partRec.Body.String())
	}
	incompleteRec := postJSON(srv, csrfCookie, "/datasets/upload/complete", map[string]any{
		"upload_ids": []string{initResp.UploadID},
	})
	if incompleteRec.Code != http.StatusBadRequest {
		t.Fatalf("incomplete complete: expected 400, got %d (body=%s)", incompleteRec.Code, incompleteRec.Body.String())
	}

	// ELF magic bytes on chunk 0 -> 400.
	elfInitRec := postJSON(srv, csrfCookie, "/datasets/upload/init", map[string]any{
		"filename": "binary.csv",
		"size":     8,
	})
	if elfInitRec.Code != http.StatusOK {
		t.Fatalf("ELF test init expected 200, got %d: %s", elfInitRec.Code, elfInitRec.Body.String())
	}
	var elfInitResp struct {
		UploadID string `json:"upload_id"`
	}
	if err := json.Unmarshal(elfInitRec.Body.Bytes(), &elfInitResp); err != nil {
		t.Fatalf("invalid ELF init JSON: %v", err)
	}
	elfChunkRec := postChunk(srv, csrfCookie, elfInitResp.UploadID, 0, []byte{0x7F, 'E', 'L', 'F', 0x00, 0x01, 0x02, 0x03})
	if elfChunkRec.Code != http.StatusBadRequest {
		t.Fatalf("ELF magic bytes on chunk 0: expected 400, got %d (body=%s)", elfChunkRec.Code, elfChunkRec.Body.String())
	}
}

func TestAppJSContainsChunkedUploadAndErrorHandlers(t *testing.T) {
	raw, err := fs.ReadFile(ui.StaticFS(), "app.js")
	if err != nil {
		t.Fatalf("failed to read embedded app.js: %v", err)
	}
	content := string(raw)

	required := []string{
		"/datasets/upload/init",
		"/datasets/upload/",
		"htmx:responseError",
		"htmx:sendError",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("app.js missing required substring %q", needle)
		}
	}
	if strings.Contains(content, ".innerHTML") {
		t.Errorf("app.js must not use .innerHTML property access or assignment")
	}
}

func extractJSListenerBodies(src, eventName string) []string {
	re := regexp.MustCompile(`addEventListener\(\s*["']` + regexp.QuoteMeta(eventName) + `["']\s*,`)
	locs := re.FindAllStringIndex(src, -1)
	bodies := make([]string, 0, len(locs))
	for _, loc := range locs {
		start := strings.IndexByte(src[loc[1]:], '{')
		if start < 0 {
			continue
		}
		openIdx := loc[1] + start
		depth := 0
		for i := openIdx; i < len(src); i++ {
			switch src[i] {
			case '{':
				depth++
			case '}':
				depth--
				if depth == 0 {
					bodies = append(bodies, src[openIdx:i+1])
					i = len(src)
				}
			}
		}
	}
	return bodies
}

func TestNotebooksLoadingOverlayAssets(t *testing.T) {
	jsRaw, err := fs.ReadFile(ui.StaticFS(), "app.js")
	if err != nil {
		t.Fatalf("failed to read embedded app.js: %v", err)
	}
	js := string(jsRaw)

	requiredJS := []string{
		"marimo-loading-overlay",
		"marimo-frame-stage",
		"loading-spinner",
		"setNotebooksLoading",
		"optimisticallyShowNotebooks",
	}
	for _, needle := range requiredJS {
		if !strings.Contains(js, needle) {
			t.Errorf("app.js missing required substring %q", needle)
		}
	}
	if strings.Contains(js, ".innerHTML") {
		t.Errorf("app.js must not use .innerHTML property access or assignment")
	}

	clearLoadingRe := regexp.MustCompile(`setNotebooksLoading\(\s*false\b`)
	for _, evt := range []string{"load", "htmx:responseError", "htmx:sendError"} {
		bodies := extractJSListenerBodies(js, evt)
		cleared := false
		for _, body := range bodies {
			if clearLoadingRe.MatchString(body) {
				cleared = true
				break
			}
		}
		if !cleared {
			t.Errorf("app.js must call setNotebooksLoading(false) inside %q event handler", evt)
		}
	}

	cssRaw, err := fs.ReadFile(ui.StaticFS(), "app.css")
	if err != nil {
		t.Fatalf("failed to read embedded app.css: %v", err)
	}
	css := string(cssRaw)

	requiredCSS := []string{
		".loading-spinner",
		".marimo-loading-overlay",
		"prefers-reduced-motion",
	}
	for _, needle := range requiredCSS {
		if !strings.Contains(css, needle) {
			t.Errorf("app.css missing required substring %q", needle)
		}
	}
}

type hookWorker struct {
	*fakeWorker
	syncCalls atomic.Int64
	onSync    func(ctx context.Context) (worker.SyncParquetResponse, error)
}

func (w *hookWorker) SyncDatasetsParquet(ctx context.Context) (worker.SyncParquetResponse, error) {
	w.syncCalls.Add(1)
	if w.onSync != nil {
		return w.onSync(ctx)
	}
	return worker.SyncParquetResponse{}, nil
}

type hookMarimo struct {
	*fakeMarimo
	startCalls atomic.Int64
	onStart    func(ctx context.Context) error
}

func (m *hookMarimo) EnsureStarted(ctx context.Context) error {
	m.startCalls.Add(1)
	if m.onStart != nil {
		return m.onStart(ctx)
	}
	return nil
}

func TestNotebooksWorkspaceRunsSyncAndStartConcurrently(t *testing.T) {
	notebooksDir := t.TempDir()
	_ = os.Chmod(notebooksDir, 0o700)
	dataDir := t.TempDir()
	_ = os.Chmod(dataDir, 0o700)

	syncEntered := make(chan struct{})
	marimoEntered := make(chan struct{})
	var syncOnce, marimoOnce sync.Once
	var syncTimedOut, marimoTimedOut atomic.Bool
	const barrierTimeout = 750 * time.Millisecond

	hw := &hookWorker{
		fakeWorker: &fakeWorker{
			datasets: []worker.Dataset{{
				ID:         "ds1",
				Name:       "raw_sales_data.csv",
				SourceType: "csv",
				Table:      "session.imported.raw_sales_data",
				ShortTable: "imported.raw_sales_data",
				Columns:    []worker.Column{{Name: "id", Type: "INTEGER"}},
				RowCount:   10,
				SchemaName: "imported",
			}},
		},
		onSync: func(_ context.Context) (worker.SyncParquetResponse, error) {
			syncOnce.Do(func() { close(syncEntered) })
			select {
			case <-marimoEntered:
				return worker.SyncParquetResponse{
					Datasets: []worker.SyncedDataset{{
						ShortTable:   "imported.raw_sales_data",
						SchemaName:   "imported",
						TableName:    "raw_sales_data",
						RelativePath: "_studio_data/imported/raw_sales_data.parquet",
						RowCount:     10,
					}},
					Count: 1,
				}, nil
			case <-time.After(barrierTimeout):
				syncTimedOut.Store(true)
				return worker.SyncParquetResponse{}, errors.New("timed out waiting for marimo.EnsureStarted concurrently")
			}
		},
	}

	hm := &hookMarimo{
		fakeMarimo: &fakeMarimo{},
		onStart: func(_ context.Context) error {
			marimoOnce.Do(func() { close(marimoEntered) })
			select {
			case <-syncEntered:
				return nil
			case <-time.After(barrierTimeout):
				marimoTimedOut.Store(true)
				return errors.New("timed out waiting for worker.SyncDatasetsParquet concurrently")
			}
		},
	}

	cfg := config.Config{
		Host:                 "127.0.0.1",
		Port:                 3000,
		DataDir:              dataDir,
		NotebooksDir:         notebooksDir,
		MarimoEnabled:        true,
		MarimoStartupTimeout: 5 * time.Second,
		MaxUploadBytes:       10 * 1024 * 1024,
		QueryTimeout:         5 * time.Second,
		IngestTimeout:        10 * time.Second,
	}
	srv := web.NewServer(cfg, hw, slog.New(slog.NewTextHandler(io.Discard, nil)), web.WithMarimo(hm))

	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/workspace/notebooks", nil))

	if syncTimedOut.Load() || marimoTimedOut.Load() {
		t.Fatalf("expected SyncDatasetsParquet and EnsureStarted to run concurrently (syncTimedOut=%v marimoTimedOut=%v)", syncTimedOut.Load(), marimoTimedOut.Load())
	}
	if hw.syncCalls.Load() != 1 || hm.startCalls.Load() != 1 {
		t.Fatalf("expected syncCalls=1 startCalls=1, got syncCalls=%d startCalls=%d", hw.syncCalls.Load(), hm.startCalls.Load())
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /workspace/notebooks expected 200, got %d: %s", rec.Code, rec.Body.String())
	}
}

func TestPrewarmNotebooks(t *testing.T) {
	t.Run("enabled_syncs_and_seeds_welcome", func(t *testing.T) {
		notebooksDir := t.TempDir()
		_ = os.Chmod(notebooksDir, 0o700)
		dataDir := t.TempDir()
		_ = os.Chmod(dataDir, 0o700)

		syncCalled := make(chan struct{})
		var syncOnce sync.Once
		hw := &hookWorker{
			fakeWorker: &fakeWorker{},
			onSync: func(_ context.Context) (worker.SyncParquetResponse, error) {
				syncOnce.Do(func() { close(syncCalled) })
				return worker.SyncParquetResponse{}, nil
			},
		}
		hm := &hookMarimo{fakeMarimo: &fakeMarimo{}}

		cfg := config.Config{
			Host:                 "127.0.0.1",
			Port:                 3000,
			DataDir:              dataDir,
			NotebooksDir:         notebooksDir,
			MarimoEnabled:        true,
			MarimoStartupTimeout: 5 * time.Second,
			MaxUploadBytes:       10 * 1024 * 1024,
			QueryTimeout:         5 * time.Second,
			IngestTimeout:        10 * time.Second,
		}
		srv := web.NewServer(cfg, hw, slog.New(slog.NewTextHandler(io.Discard, nil)), web.WithMarimo(hm))

		srv.PrewarmNotebooks(context.Background())

		select {
		case <-syncCalled:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for PrewarmNotebooks to invoke SyncDatasetsParquet")
		}

		welcomePath := filepath.Join(notebooksDir, "welcome_studio.py")
		deadline := time.Now().Add(2 * time.Second)
		ticker := time.NewTicker(20 * time.Millisecond)
		defer ticker.Stop()
		for {
			if _, err := os.Stat(welcomePath); err == nil {
				break
			}
			if time.Now().After(deadline) {
				t.Fatalf("timed out waiting for PrewarmNotebooks to seed %s", welcomePath)
			}
			<-ticker.C
		}
	})

	disabledCases := []struct {
		name          string
		marimoEnabled bool
		withMarimo    bool
	}{
		{name: "disabled_flag", marimoEnabled: false, withMarimo: true},
		{name: "nil_manager", marimoEnabled: true, withMarimo: false},
	}
	for _, tc := range disabledCases {
		t.Run(tc.name, func(t *testing.T) {
			notebooksDir := t.TempDir()
			_ = os.Chmod(notebooksDir, 0o700)
			dataDir := t.TempDir()
			_ = os.Chmod(dataDir, 0o700)

			hw := &hookWorker{fakeWorker: &fakeWorker{}}
			cfg := config.Config{
				Host:                 "127.0.0.1",
				Port:                 3000,
				DataDir:              dataDir,
				NotebooksDir:         notebooksDir,
				MarimoEnabled:        tc.marimoEnabled,
				MarimoStartupTimeout: 5 * time.Second,
				MaxUploadBytes:       10 * 1024 * 1024,
				QueryTimeout:         5 * time.Second,
				IngestTimeout:        10 * time.Second,
			}
			var opts []web.ServerOption
			if tc.withMarimo {
				opts = append(opts, web.WithMarimo(&hookMarimo{fakeMarimo: &fakeMarimo{}}))
			}
			srv := web.NewServer(cfg, hw, slog.New(slog.NewTextHandler(io.Discard, nil)), opts...)

			srv.PrewarmNotebooks(context.Background())

			time.Sleep(150 * time.Millisecond)
			if got := hw.syncCalls.Load(); got != 0 {
				t.Fatalf("expected 0 SyncDatasetsParquet calls when disabled, got %d", got)
			}
			welcomePath := filepath.Join(notebooksDir, "welcome_studio.py")
			if _, err := os.Stat(welcomePath); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("expected %s not to be created when disabled, err=%v", welcomePath, err)
			}
		})
	}
}

func TestNotebooksRailRefreshEndpoint(t *testing.T) {
	t.Run("disabled_returns_503", func(t *testing.T) {
		cfg := config.Config{
			Host:           "127.0.0.1",
			Port:           3000,
			DataDir:        t.TempDir(),
			NotebooksDir:   t.TempDir(),
			MarimoEnabled:  false,
			MaxUploadBytes: 10 * 1024 * 1024,
			QueryTimeout:   5 * time.Second,
			IngestTimeout:  10 * time.Second,
		}
		srv := web.NewServer(cfg, &fakeWorker{}, slog.New(slog.NewTextHandler(io.Discard, nil)))
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/rail", nil))
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("expected 503 when marimo disabled, got %d: %s", rec.Code, rec.Body.String())
		}
	})

	t.Run("enabled_renders_rail_without_oob_or_side_effects", func(t *testing.T) {
		notebooksDir := t.TempDir()
		_ = os.Chmod(notebooksDir, 0o700)
		dataDir := t.TempDir()
		_ = os.Chmod(dataDir, 0o700)

		for _, name := range []string{"renamed_analysis.py", "other.py"} {
			if err := os.WriteFile(filepath.Join(notebooksDir, name), []byte("import marimo\napp = marimo.App()\n"), 0o600); err != nil {
				t.Fatalf("write %s: %v", name, err)
			}
		}

		fw := &fakeWorker{}
		fm := &fakeMarimo{}
		cfg := config.Config{
			Host:                 "127.0.0.1",
			Port:                 3000,
			DataDir:              dataDir,
			NotebooksDir:         notebooksDir,
			MarimoEnabled:        true,
			MarimoStartupTimeout: 5 * time.Second,
			MaxUploadBytes:       10 * 1024 * 1024,
			QueryTimeout:         5 * time.Second,
			IngestTimeout:        10 * time.Second,
		}
		srv := web.NewServer(cfg, fw, slog.New(slog.NewTextHandler(io.Discard, nil)), web.WithMarimo(fm))

		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/rail?file=renamed_analysis.py", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for /notebooks-control/rail?file=renamed_analysis.py, got %d: %s", rec.Code, rec.Body.String())
		}
		body := rec.Body.String()
		if !strings.Contains(body, `id="notebooks-rail"`) {
			t.Fatalf("expected id=\"notebooks-rail\" in body, got: %s", body)
		}
		if strings.Contains(body, "hx-swap-oob") {
			t.Fatalf("expected rail refresh response NOT to contain hx-swap-oob, got: %s", body)
		}
		if !strings.Contains(body, "renamed_analysis.py") || !strings.Contains(body, "other.py") {
			t.Fatalf("expected both notebooks in rail response, got: %s", body)
		}
		if trig := rec.Header().Get("HX-Trigger"); trig != "" {
			t.Fatalf("expected empty HX-Trigger header, got %q", trig)
		}
		if fw.syncParquetCalls != 0 {
			t.Fatalf("expected syncParquetCalls == 0, got %d", fw.syncParquetCalls)
		}
		if fm.started != 0 {
			t.Fatalf("expected fm.started == 0, got %d", fm.started)
		}

		cards := strings.Split(body, "rounded-lg border")
		foundActive := false
		for _, card := range cards[1:] {
			if strings.Contains(card, "renamed_analysis.py") {
				if strings.Contains(card, "bg-accent-soft") {
					foundActive = true
				}
				break
			}
		}
		if !foundActive {
			t.Fatalf("expected renamed_analysis.py card to have active bg-accent-soft class, got: %s", body)
		}

		// Invalid traversal file query parameter is safely ignored.
		travRec := httptest.NewRecorder()
		srv.ServeHTTP(travRec, httptest.NewRequest(http.MethodGet, testOrigin+"/notebooks-control/rail?file="+url.QueryEscape("../evil.py"), nil))
		if travRec.Code != http.StatusOK {
			t.Fatalf("expected 200 for traversal query param, got %d: %s", travRec.Code, travRec.Body.String())
		}
		travBody := travRec.Body.String()
		if strings.Contains(travBody, "../evil.py") {
			t.Fatalf("rail response must not echo traversal filename ../evil.py, got: %s", travBody)
		}
		if !strings.Contains(travBody, "renamed_analysis.py") || !strings.Contains(travBody, "other.py") {
			t.Fatalf("expected rail fallback to list real notebooks, got: %s", travBody)
		}
		if fw.syncParquetCalls != 0 {
			t.Fatalf("expected syncParquetCalls == 0 after traversal request, got %d", fw.syncParquetCalls)
		}
		if fm.started != 0 {
			t.Fatalf("expected fm.started == 0 after traversal request, got %d", fm.started)
		}
	})
}

func TestAppJSNotebooksRenameSyncHooks(t *testing.T) {
	raw, err := fs.ReadFile(ui.StaticFS(), "app.js")
	if err != nil {
		t.Fatalf("failed to read embedded app.js: %v", err)
	}
	content := string(raw)

	required := []string{
		"/notebooks-control/rail",
		"/notebooks/api/kernel/rename",
		"/notebooks/api/files/move",
		"isMarimoFileMutationUrl",
		"refreshNotebooksRail",
		"__studioHistoryPatched",
		"__studioFetchPatched",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("app.js missing required substring %q", needle)
		}
	}
	if strings.Contains(content, ".innerHTML") {
		t.Errorf("app.js must not use .innerHTML property access or assignment")
	}
}
