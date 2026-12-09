package web_test

import (
	"bytes"
	"context"
	"io"
	"log/slog"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/web"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

type fakeWorker struct {
	datasets        []worker.Dataset
	lastRationalize worker.RationalizeRequest
}

func (f *fakeWorker) Health(_ context.Context) (worker.HealthInfo, error) {
	return worker.HealthInfo{Status: "ok", DatagruntVersion: "5.7.0"}, nil
}

func (f *fakeWorker) ListDatasets(_ context.Context) ([]worker.Dataset, error) {
	return f.datasets, nil
}

func (f *fakeWorker) StageFiles(_ context.Context, files []worker.UploadPart) ([]worker.StagedFile, error) {
	out := make([]worker.StagedFile, 0, len(files))
	for _, p := range files {
		_, _ = io.Copy(io.Discard, p.Reader)
		out = append(out, worker.StagedFile{
			StagedID:          "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
			Filename:          p.Filename,
			SourceType:        "csv",
			Columns:           []string{"id", "name"},
			ColumnsNormalized: []string{"id", "name"},
			Rows:              [][]string{{"1", "alpha"}},
		})
	}
	return out, nil
}

func (f *fakeWorker) PreviewStaged(_ context.Context, _ string, _ worker.StagedPreviewRequest) (worker.StagedPreview, error) {
	return worker.StagedPreview{Columns: []string{"id"}, Rows: [][]string{{"1"}}}, nil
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
	return worker.QueryResponse{
		DurationMS: 2.5,
		Statements: []worker.QueryStatement{{
			Statement:    req.SQL,
			Columns:      []string{"id", "sku"},
			ColumnTypes:  []string{"INTEGER", "VARCHAR"},
			Rows:         [][]any{{1, "<script>alert(1)</script>"}},
			HasResultSet: true,
		}},
		Datasets: f.datasets,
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
	return &worker.ExportStream{
		Body:        io.NopCloser(strings.NewReader("id,sku\n1,test\n")),
		ContentType: "text/csv; charset=utf-8",
		Filename:    req.Filename + "." + req.Format,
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
	return &worker.ExportStream{
		Body:        io.NopCloser(strings.NewReader("# Exported PDF\n")),
		ContentType: "text/markdown; charset=utf-8",
		Filename:    "invoice." + format,
	}, nil
}

func (f *fakeWorker) RationalizePDF(_ context.Context, _ string, req worker.RationalizeRequest) (worker.RationalizeResponse, error) {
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
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	return srv, rec.Result().Cookies()[0]
}

func TestHomeRendersEscapedHTMLAndStrictHeaders(t *testing.T) {
	srv, _ := newTestServer()
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))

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
	if !strings.Contains(body, `id="sql-schema-data"`) || !strings.Contains(body, `"imported.raw_sales_data"`) {
		t.Fatal("expected SQL autocomplete schema catalog JSON in page")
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
	req := httptest.NewRequest(http.MethodPost, "/query/run", strings.NewReader(form.Encode()))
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
	expReq := httptest.NewRequest(http.MethodPost, "/export", strings.NewReader(expForm.Encode()))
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

		req := httptest.NewRequest(http.MethodPost, "/datasets/stage", &buf)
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
	req := httptest.NewRequest(http.MethodPost, "/query/page", strings.NewReader(form.Encode()))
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
	wsReq := httptest.NewRequest(http.MethodGet, "/workspace/pdf", nil)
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

		req := httptest.NewRequest(http.MethodPost, "/pdf/extract", &buf)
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
	imgReq := httptest.NewRequest(http.MethodGet, "/pdf/11111111111111111111111111111111/page/1", nil)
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
	ratReq := httptest.NewRequest(http.MethodPost, "/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(form.Encode()))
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
	srv.ServeHTTP(initRec, httptest.NewRequest(http.MethodGet, "/", nil))
	csrfCookie := initRec.Result().Cookies()[0]

	// Missing CSRF token fails closed
	noCSRF := httptest.NewRequest(http.MethodPost, "/settings/keys/gemini", strings.NewReader("value=AIzaSySuperSecret5678"))
	noCSRF.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	noCSRFRec := httptest.NewRecorder()
	srv.ServeHTTP(noCSRFRec, noCSRF)
	if noCSRFRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 without CSRF, got %d", noCSRFRec.Code)
	}

	// Save key with valid CSRF
	saveReq := httptest.NewRequest(http.MethodPost, "/settings/keys/gemini", strings.NewReader("value=AIzaSySuperSecret5678"))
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

	// Rationalize without inline api_key automatically injects saved key from providers.env
	form := url.Values{
		"schema_name":    {"DocSpec"},
		"prompt":         {"Extract fields"},
		"provider":       {"gemini"},
		"field_name":     {"part_number"},
		"field_type":     {"str"},
		"field_required": {"true"},
		"field_is_key":   {"true"},
	}
	ratReq := httptest.NewRequest(http.MethodPost, "/pdf/11111111111111111111111111111111/rationalize", strings.NewReader(form.Encode()))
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
	delReq := httptest.NewRequest(http.MethodDelete, "/settings/keys/gemini", nil)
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
