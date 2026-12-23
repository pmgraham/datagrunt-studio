package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// UploadPart represents a single uploaded file streamed to the worker.
type UploadPart struct {
	Filename string
	Reader   io.Reader
}

// ExportStream holds a live download stream returned from POST /export.
type ExportStream struct {
	Body        io.ReadCloser
	ContentType string
	Filename    string
}

// Client defines the narrow boundary between Go web handlers and the Python worker.
type Client interface {
	Health(ctx context.Context) (HealthInfo, error)
	ListDatasets(ctx context.Context) ([]Dataset, error)
	StageFiles(ctx context.Context, files []UploadPart) ([]StagedFile, error)
	PreviewStaged(ctx context.Context, stagedID string, req StagedPreviewRequest) (StagedPreview, error)
	ConfirmImport(ctx context.Context, items []ConfirmItem) (ConfirmResponse, error)
	DeleteDataset(ctx context.Context, id string) ([]Dataset, error)
	CastColumn(ctx context.Context, id string, req CastRequest) (CastResponse, error)
	MoveSchema(ctx context.Context, id string, schemaName string) ([]Dataset, error)
	RunQuery(ctx context.Context, req QueryRequest) (QueryResponse, error)
	PageQuery(ctx context.Context, req PageRequest) (PageResponse, error)
	Export(ctx context.Context, req ExportRequest) (*ExportStream, error)
	ResetSession(ctx context.Context) ([]Dataset, error)
	SyncDatasetsParquet(ctx context.Context) (SyncParquetResponse, error)

	ListPDFs(ctx context.Context) (PDFListResponse, error)
	GetPDF(ctx context.Context, docID string) (PDFDetailResponse, error)
	ExtractPDF(ctx context.Context, file UploadPart, opts PDFExtractOptions) (PDFExtractResponse, error)
	DeletePDF(ctx context.Context, docID string) (PDFDeleteResponse, error)
	IngestPDFTable(ctx context.Context, docID string, tableIdx int) (PDFIngestTableResponse, error)
	FetchPDFPageImage(ctx context.Context, docID string, pageNum int) (*ExportStream, error)
	FetchPDFFigureImage(ctx context.Context, docID string, filename string) (*ExportStream, error)
	ExportPDF(ctx context.Context, docID string, format string) (*ExportStream, error)
	RationalizePDF(ctx context.Context, docID string, req RationalizeRequest) (RationalizeResponse, error)
}

// HTTPClient implements Client over loopback HTTP with shared-token authentication.
type HTTPClient struct {
	baseURL string
	token   string
	http    *http.Client
}

// NewHTTPClient creates a typed worker client targeting baseURL.
func NewHTTPClient(baseURL, token string) *HTTPClient {
	return &HTTPClient{
		baseURL: strings.TrimRight(baseURL, "/"),
		token:   token,
		http: &http.Client{
			Timeout: 0, // Per-request deadlines are governed by ctx.
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
			Transport: &http.Transport{
				MaxIdleConns:        16,
				MaxIdleConnsPerHost: 16,
				IdleConnTimeout:     60 * time.Second,
			},
		},
	}
}

func (c *HTTPClient) doJSON(ctx context.Context, method, path string, body any, out any) error {
	var bodyReader io.Reader
	if body != nil {
		payload, err := json.Marshal(body)
		if err != nil {
			return fmt.Errorf("encode request: %w", err)
		}
		bodyReader = bytes.NewReader(payload)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+path, bodyReader)
	if err != nil {
		return err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.token != "" {
		req.Header.Set("X-Worker-Token", c.token)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("worker request %s %s: %w", method, path, err)
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 300 {
		return decodeAPIError(resp)
	}
	if out != nil {
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
			return fmt.Errorf("decode worker response: %w", err)
		}
	}
	return nil
}

func decodeAPIError(resp *http.Response) error {
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 8192))
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return &APIError{StatusCode: resp.StatusCode, Detail: fmt.Sprintf("worker returned unexpected redirect (HTTP %d)", resp.StatusCode)}
	}
	if resp.StatusCode == http.StatusUnprocessableEntity {
		return &APIError{StatusCode: resp.StatusCode, Detail: "Invalid request parameters."}
	}
	var envelope struct {
		Detail json.RawMessage `json:"detail"`
	}
	if err := json.Unmarshal(raw, &envelope); err == nil && len(envelope.Detail) > 0 {
		var detailStr string
		if err := json.Unmarshal(envelope.Detail, &detailStr); err == nil {
			if detailStr = strings.TrimSpace(detailStr); detailStr != "" {
				return &APIError{StatusCode: resp.StatusCode, Detail: detailStr}
			}
		}
		return &APIError{StatusCode: resp.StatusCode, Detail: "Invalid request parameters."}
	}
	msg := strings.TrimSpace(string(raw))
	if msg == "" {
		msg = http.StatusText(resp.StatusCode)
	}
	return &APIError{StatusCode: resp.StatusCode, Detail: msg}
}

func (c *HTTPClient) Health(ctx context.Context) (HealthInfo, error) {
	var out HealthInfo
	err := c.doJSON(ctx, http.MethodGet, "/health", nil, &out)
	return out, err
}

func (c *HTTPClient) ListDatasets(ctx context.Context) ([]Dataset, error) {
	var out struct {
		Datasets []Dataset `json:"datasets"`
	}
	err := c.doJSON(ctx, http.MethodGet, "/datasets", nil, &out)
	return out.Datasets, err
}

// StageFiles streams uploaded files to the worker with O(1) memory via io.Pipe.
func (c *HTTPClient) StageFiles(ctx context.Context, files []UploadPart) ([]StagedFile, error) {
	pr, pw := io.Pipe()
	mw := multipart.NewWriter(pw)

	go func() {
		defer pw.Close()
		for _, f := range files {
			part, err := mw.CreateFormFile("files", f.Filename)
			if err != nil {
				_ = pw.CloseWithError(err)
				return
			}
			if _, err := io.Copy(part, f.Reader); err != nil {
				_ = pw.CloseWithError(err)
				return
			}
		}
		if err := mw.Close(); err != nil {
			_ = pw.CloseWithError(err)
		}
	}()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/datasets/stage", pr)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	if c.token != "" {
		req.Header.Set("X-Worker-Token", c.token)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("stage upload: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 300 {
		return nil, decodeAPIError(resp)
	}
	var out struct {
		Files []StagedFile `json:"files"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, fmt.Errorf("decode stage response: %w", err)
	}
	return out.Files, nil
}

func (c *HTTPClient) PreviewStaged(ctx context.Context, stagedID string, req StagedPreviewRequest) (StagedPreview, error) {
	var out StagedPreview
	path := "/datasets/staged/" + url.PathEscape(stagedID) + "/preview"
	err := c.doJSON(ctx, http.MethodPost, path, req, &out)
	return out, err
}

func (c *HTTPClient) ConfirmImport(ctx context.Context, items []ConfirmItem) (ConfirmResponse, error) {
	var out ConfirmResponse
	err := c.doJSON(ctx, http.MethodPost, "/datasets/confirm", map[string]any{"items": items}, &out)
	return out, err
}

func (c *HTTPClient) DeleteDataset(ctx context.Context, id string) ([]Dataset, error) {
	var out struct {
		Datasets []Dataset `json:"datasets"`
	}
	err := c.doJSON(ctx, http.MethodDelete, "/datasets/"+url.PathEscape(id), nil, &out)
	return out.Datasets, err
}

func (c *HTTPClient) CastColumn(ctx context.Context, id string, req CastRequest) (CastResponse, error) {
	var out CastResponse
	err := c.doJSON(ctx, http.MethodPost, "/datasets/"+url.PathEscape(id)+"/cast", req, &out)
	return out, err
}

func (c *HTTPClient) MoveSchema(ctx context.Context, id string, schemaName string) ([]Dataset, error) {
	var out struct {
		Datasets []Dataset `json:"datasets"`
	}
	err := c.doJSON(ctx, http.MethodPost, "/datasets/"+url.PathEscape(id)+"/schema", map[string]string{
		"schema_name": schemaName,
	}, &out)
	return out.Datasets, err
}

func (c *HTTPClient) RunQuery(ctx context.Context, req QueryRequest) (QueryResponse, error) {
	var out QueryResponse
	err := c.doJSON(ctx, http.MethodPost, "/query", req, &out)
	return out, err
}

func (c *HTTPClient) PageQuery(ctx context.Context, req PageRequest) (PageResponse, error) {
	var out PageResponse
	err := c.doJSON(ctx, http.MethodPost, "/page", req, &out)
	return out, err
}

func (c *HTTPClient) Export(ctx context.Context, req ExportRequest) (*ExportStream, error) {
	payload, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/export", bytes.NewReader(payload))
	if err != nil {
		return nil, err
	}
	httpReq.Header.Set("Content-Type", "application/json")
	if c.token != "" {
		httpReq.Header.Set("X-Worker-Token", c.token)
	}

	resp, err := c.http.Do(httpReq)
	if err != nil {
		return nil, fmt.Errorf("export request: %w", err)
	}
	if resp.StatusCode >= 300 {
		defer resp.Body.Close()
		return nil, decodeAPIError(resp)
	}

	filename := req.Filename + "." + req.Format
	if cd := resp.Header.Get("Content-Disposition"); cd != "" {
		if _, params, err := mime.ParseMediaType(cd); err == nil && params["filename"] != "" {
			filename = params["filename"]
		}
	}
	return &ExportStream{
		Body:        resp.Body,
		ContentType: resp.Header.Get("Content-Type"),
		Filename:    filename,
	}, nil
}

func (c *HTTPClient) ResetSession(ctx context.Context) ([]Dataset, error) {
	var out struct {
		Datasets []Dataset `json:"datasets"`
	}
	err := c.doJSON(ctx, http.MethodPost, "/session/reset", nil, &out)
	return out.Datasets, err
}

func (c *HTTPClient) SyncDatasetsParquet(ctx context.Context) (SyncParquetResponse, error) {
	var out SyncParquetResponse
	err := c.doJSON(ctx, http.MethodPost, "/datasets/sync-parquet", nil, &out)
	return out, err
}

func (c *HTTPClient) ListPDFs(ctx context.Context) (PDFListResponse, error) {
	var out PDFListResponse
	err := c.doJSON(ctx, http.MethodGet, "/pdf", nil, &out)
	return out, err
}

func (c *HTTPClient) GetPDF(ctx context.Context, docID string) (PDFDetailResponse, error) {
	var out PDFDetailResponse
	err := c.doJSON(ctx, http.MethodGet, "/pdf/"+url.PathEscape(docID), nil, &out)
	return out, err
}

// ExtractPDF streams a PDF upload and extraction parameters to the worker with O(1) memory.
func (c *HTTPClient) ExtractPDF(ctx context.Context, file UploadPart, opts PDFExtractOptions) (PDFExtractResponse, error) {
	pr, pw := io.Pipe()
	mw := multipart.NewWriter(pw)

	go func() {
		defer pw.Close()
		if opts.OCR != "" {
			if err := mw.WriteField("ocr", opts.OCR); err != nil {
				_ = pw.CloseWithError(err)
				return
			}
		}
		if opts.DPI > 0 {
			if err := mw.WriteField("dpi", fmt.Sprintf("%d", opts.DPI)); err != nil {
				_ = pw.CloseWithError(err)
				return
			}
		}
		if opts.Password != "" {
			if err := mw.WriteField("password", opts.Password); err != nil {
				_ = pw.CloseWithError(err)
				return
			}
		}
		part, err := mw.CreateFormFile("file", file.Filename)
		if err != nil {
			_ = pw.CloseWithError(err)
			return
		}
		if _, err := io.Copy(part, file.Reader); err != nil {
			_ = pw.CloseWithError(err)
			return
		}
		if err := mw.Close(); err != nil {
			_ = pw.CloseWithError(err)
		}
	}()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/pdf/extract", pr)
	if err != nil {
		return PDFExtractResponse{}, err
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	if c.token != "" {
		req.Header.Set("X-Worker-Token", c.token)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return PDFExtractResponse{}, fmt.Errorf("extract pdf: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 300 {
		return PDFExtractResponse{}, decodeAPIError(resp)
	}
	var out PDFExtractResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return PDFExtractResponse{}, fmt.Errorf("decode extract response: %w", err)
	}
	return out, nil
}

func (c *HTTPClient) DeletePDF(ctx context.Context, docID string) (PDFDeleteResponse, error) {
	var out PDFDeleteResponse
	err := c.doJSON(ctx, http.MethodDelete, "/pdf/"+url.PathEscape(docID), nil, &out)
	return out, err
}

func (c *HTTPClient) IngestPDFTable(ctx context.Context, docID string, tableIdx int) (PDFIngestTableResponse, error) {
	var out PDFIngestTableResponse
	path := fmt.Sprintf("/pdf/%s/tables/%d/ingest", url.PathEscape(docID), tableIdx)
	err := c.doJSON(ctx, http.MethodPost, path, nil, &out)
	return out, err
}

func (c *HTTPClient) streamGet(ctx context.Context, path, defaultFilename string) (*ExportStream, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+path, nil)
	if err != nil {
		return nil, err
	}
	if c.token != "" {
		req.Header.Set("X-Worker-Token", c.token)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("worker stream %s: %w", path, err)
	}
	if resp.StatusCode >= 300 {
		defer resp.Body.Close()
		return nil, decodeAPIError(resp)
	}
	filename := defaultFilename
	if cd := resp.Header.Get("Content-Disposition"); cd != "" {
		if _, params, err := mime.ParseMediaType(cd); err == nil && params["filename"] != "" {
			filename = params["filename"]
		}
	}
	return &ExportStream{
		Body:        resp.Body,
		ContentType: resp.Header.Get("Content-Type"),
		Filename:    filename,
	}, nil
}

func (c *HTTPClient) FetchPDFPageImage(ctx context.Context, docID string, pageNum int) (*ExportStream, error) {
	path := fmt.Sprintf("/pdf/%s/page/%d", url.PathEscape(docID), pageNum)
	return c.streamGet(ctx, path, fmt.Sprintf("page_%d.png", pageNum))
}

func (c *HTTPClient) FetchPDFFigureImage(ctx context.Context, docID string, filename string) (*ExportStream, error) {
	path := fmt.Sprintf("/pdf/%s/figure/%s", url.PathEscape(docID), url.PathEscape(filename))
	return c.streamGet(ctx, path, filename)
}

func (c *HTTPClient) ExportPDF(ctx context.Context, docID string, format string) (*ExportStream, error) {
	path := fmt.Sprintf("/pdf/%s/export?format=%s", url.PathEscape(docID), url.QueryEscape(format))
	return c.streamGet(ctx, path, "document."+format)
}

func (c *HTTPClient) RationalizePDF(ctx context.Context, docID string, req RationalizeRequest) (RationalizeResponse, error) {
	var out RationalizeResponse
	err := c.doJSON(ctx, http.MethodPost, "/pdf/"+url.PathEscape(docID)+"/rationalize", req, &out)
	return out, err
}
