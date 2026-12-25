package web

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"mime"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/a-h/templ"
	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/marimo"
	"github.com/pmgraham/datagrunt-studio/internal/secrets"
	"github.com/pmgraham/datagrunt-studio/internal/security"
	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

const (
	defaultPageSize         = 50
	configDefaultPDFTimeout = 180 * time.Second
)

// ServerOption configures optional components on a Server.
type ServerOption func(*Server)

// WithMarimo wires a managed marimo sidecar manager into the Server.
func WithMarimo(mgr marimo.Manager) ServerOption {
	return func(s *Server) {
		s.marimo = mgr
	}
}

// Server wires HTTP routes, security middleware, and the managed Python worker client.
type Server struct {
	cfg     config.Config
	worker  worker.Client
	marimo  marimo.Manager
	secrets *secrets.Store
	uploads *chunkedUploadStore
	logger  *slog.Logger
	handler http.Handler
}

// NewServer constructs a fully wired Datagrunt Studio HTTP server.
func NewServer(cfg config.Config, client worker.Client, logger *slog.Logger, opts ...ServerOption) *Server {
	secretsDir := cfg.SecretsDir
	if secretsDir == "" {
		secretsDir = cfg.DataDir
	}
	uploadBaseDir := cfg.DataDir
	if uploadBaseDir == "" {
		uploadBaseDir = os.TempDir()
	}
	s := &Server{
		cfg:     cfg,
		worker:  client,
		secrets: secrets.NewStore(secretsDir),
		uploads: newChunkedUploadStore(uploadBaseDir, logger),
		logger:  logger,
	}
	for _, opt := range opts {
		if opt != nil {
			opt(s)
		}
	}

	mux := http.NewServeMux()
	staticHandler := http.StripPrefix("/static/", http.FileServer(http.FS(ui.StaticFS())))
	mux.Handle("GET /static/{path...}", staticHandler)

	mux.HandleFunc("GET /health", s.handleHealth)
	mux.HandleFunc("GET /{$}", s.handleHome)
	mux.HandleFunc("POST /session/reset", s.handleSessionReset)
	mux.HandleFunc("GET /workbench/tab", s.handleWorkbenchTab)

	mux.HandleFunc("GET /datasets/import-reset", s.handleImportReset)
	mux.HandleFunc("POST /datasets/stage", s.handleStageFiles)
	mux.HandleFunc("POST /datasets/upload/init", s.handleInitChunkedUpload)
	mux.HandleFunc("POST /datasets/upload/{id}/chunk", s.handleUploadChunk)
	mux.HandleFunc("POST /datasets/upload/complete", s.handleCompleteChunkedUpload)
	mux.HandleFunc("POST /datasets/staged/{id}/preview", s.handlePreviewStaged)
	mux.HandleFunc("POST /datasets/confirm", s.handleConfirmImport)
	mux.HandleFunc("GET /datasets/{id}/select", s.handleSelectDataset)
	mux.HandleFunc("DELETE /datasets/{id}", s.handleDeleteDataset)
	mux.HandleFunc("POST /datasets/{id}/cast", s.handleCastColumn)

	mux.HandleFunc("POST /query/run", s.handleRunQuery)
	mux.HandleFunc("POST /query/clean", s.handleRunClean)
	mux.HandleFunc("POST /query/join", s.handleRunJoin)
	mux.HandleFunc("POST /query/page", s.handlePageQuery)
	mux.HandleFunc("POST /export", s.handleExport)

	mux.HandleFunc("GET /workspace/tabular", s.handleWorkspaceTabular)
	mux.HandleFunc("GET /workspace/pdf", s.handleWorkspacePDF)
	mux.HandleFunc("GET /workspace/notebooks", s.handleWorkspaceNotebooks)
	mux.HandleFunc("GET /notebooks-control/rail", s.handleNotebooksRail)
	mux.HandleFunc("GET /notebooks-control/select", s.handleSelectNotebook)
	mux.HandleFunc("POST /notebooks-control/create", s.handleCreateNotebook)
	mux.HandleFunc("DELETE /notebooks-control/files/{name}", s.handleDeleteNotebook)
	mux.HandleFunc("POST /notebooks-control/sync-datasets", s.handleSyncNotebookDatasets)
	mux.HandleFunc("POST /notebooks-control/open-sql", s.handleOpenSQLInMarimo)
	mux.HandleFunc("POST /notebooks-control/restart", s.handleRestartMarimo)
	mux.HandleFunc("/notebooks", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/notebooks/", http.StatusTemporaryRedirect)
	})
	mux.HandleFunc("/notebooks/{path...}", s.handleNotebooksProxy)

	mux.HandleFunc("POST /pdf/extract", s.handleExtractPDF)
	mux.HandleFunc("GET /pdf/{id}/select", s.handleSelectPDF)
	mux.HandleFunc("DELETE /pdf/{id}", s.handleDeletePDF)
	mux.HandleFunc("GET /pdf/{id}/page/{num}", s.handlePDFPageImage)
	mux.HandleFunc("GET /pdf/{id}/figure/{name}", s.handlePDFFigureImage)
	mux.HandleFunc("POST /pdf/{id}/tables/{idx}/ingest", s.handleIngestPDFTable)
	mux.HandleFunc("GET /pdf/{id}/export", s.handleExportPDF)
	mux.HandleFunc("POST /pdf/{id}/rationalize", s.handleRationalizePDF)
	mux.HandleFunc("GET /pdf/{id}/open-sql", s.handleOpenPDFTableInSQL)

	mux.HandleFunc("GET /settings/keys", s.handleGetKeysModal)
	mux.HandleFunc("GET /settings/models", s.handleListModels)
	mux.HandleFunc("POST /settings/keys/{provider}", s.handleSaveProviderKey)
	mux.HandleFunc("DELETE /settings/keys/{provider}", s.handleDeleteProviderKey)
	mux.HandleFunc("POST /settings/keys/{provider}/test", s.handleTestProviderKey)

	limiter := security.NewRateLimiter(30, 80)
	s.handler = security.HeadersMiddleware(
		limiter.Middleware(
			security.HostValidationMiddleware(cfg.Port, cfg.AllowNonLoopback)(
				security.CSRFMiddlewareWithOptions(cfg.TrustHTTPSProxy)(mux),
			),
		),
	)
	return s
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.handler.ServeHTTP(w, r)
}

func (s *Server) render(w http.ResponseWriter, r *http.Request, status int, comps ...templ.Component) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(status)
	for _, c := range comps {
		if err := c.Render(r.Context(), w); err != nil {
			s.logger.Error("template render failed", "err", err)
			return
		}
	}
}

func (s *Server) setToastTrigger(w http.ResponseWriter, message, level string, extra map[string]any) {
	payload := map[string]any{
		"studio:toast": map[string]string{
			"message": message,
			"level":   level,
		},
	}
	for k, v := range extra {
		payload[k] = v
	}
	if raw, err := json.Marshal(payload); err == nil {
		w.Header().Set("HX-Trigger", string(raw))
	}
}

func safeErrorMessage(err error, fallback string) string {
	var apiErr *worker.APIError
	if errors.As(err, &apiErr) && strings.TrimSpace(apiErr.Detail) != "" {
		return apiErr.Detail
	}
	return fallback
}

var forbiddenQuerySecretParams = map[string]bool{
	"value":             true,
	"password":          true,
	"api_key":           true,
	"secondary_api_key": true,
}

func hasQuerySecretParam(r *http.Request) bool {
	for k := range r.URL.Query() {
		if forbiddenQuerySecretParams[strings.ToLower(k)] {
			return true
		}
	}
	return false
}

func contentDispositionAttachment(filename string) string {
	safeName := security.SanitizeFilename(filename)
	cd := mime.FormatMediaType("attachment", map[string]string{"filename": safeName})
	if cd == "" {
		return `attachment; filename="download"`
	}
	return cd
}

func (s *Server) buildPageVM(ctx context.Context) (ui.PageVM, error) {
	qCtx, cancel := context.WithTimeout(ctx, s.cfg.QueryTimeout)
	defer cancel()

	health, _ := s.worker.Health(qCtx)
	datasets, err := s.worker.ListDatasets(qCtx)
	if err != nil {
		return ui.PageVM{}, err
	}

	vm := ui.PageVM{
		DatagruntVersion:   health.DatagruntVersion,
		WorkspaceMode:      "tabular",
		MarimoEnabled:      s.marimoAvailable(),
		ConfiguredKeyCount: s.secrets.ConfiguredSecretCount(),
		Datasets:           datasets,
		Workbench: ui.WorkbenchVM{
			ActiveTab: "sql",
			Datasets:  datasets,
			CastTypes: sqlgen.ValidCastTypes,
		},
		Results: ui.ResultsVM{
			Limit:      defaultPageSize,
			ExportName: "query_export",
		},
	}
	if vm.MarimoEnabled {
		vm.Notebooks = s.buildNotebooksVM("", nil)
	}

	if len(datasets) > 0 {
		first := datasets[0]
		vm.ActiveDatasetID = first.ID
		sql := "SELECT *\nFROM " + sqlgen.QuoteIdent(first.ShortTable)
		vm.Workbench.SQL = sql
		vm.Workbench.CleanTable = first.ShortTable
		vm.Workbench.JoinLeft = first.ShortTable
		if len(datasets) > 1 {
			vm.Workbench.JoinRight = datasets[1].ShortTable
		} else {
			vm.Workbench.JoinRight = first.ShortTable
		}
		if page, pageErr := s.worker.PageQuery(qCtx, worker.PageRequest{
			SQL:           sql,
			Offset:        0,
			Limit:         defaultPageSize,
			SortDirection: "asc",
		}); pageErr == nil {
			vm.Results = ui.ResultsVM{
				SQL:           sql,
				Columns:       page.Columns,
				ColumnTypes:   page.ColumnTypes,
				Rows:          page.Rows,
				Total:         page.Total,
				Offset:        page.Offset,
				Limit:         page.Limit,
				DurationMS:    page.DurationMS,
				HasResultSet:  true,
				ExportName:    strings.TrimSuffix(first.Name, ".csv"),
				SortDirection: "asc",
			}
		}
	}
	return vm, nil
}

func toDatasetRefs(datasets []worker.Dataset) []sqlgen.DatasetRef {
	refs := make([]sqlgen.DatasetRef, 0, len(datasets))
	for _, ds := range datasets {
		sheet := ""
		if ds.Sheet != nil {
			sheet = *ds.Sheet
		}
		refs = append(refs, sqlgen.DatasetRef{
			Name:       ds.Name,
			SourceType: ds.SourceType,
			ShortTable: ds.ShortTable,
			Sheet:      sheet,
		})
	}
	return refs
}
