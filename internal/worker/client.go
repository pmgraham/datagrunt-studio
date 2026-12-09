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

	if resp.StatusCode >= 400 {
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
	var parsed struct {
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal(raw, &parsed); err == nil && parsed.Detail != "" {
		return &APIError{StatusCode: resp.StatusCode, Detail: parsed.Detail}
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

	if resp.StatusCode >= 400 {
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
	if resp.StatusCode >= 400 {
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
