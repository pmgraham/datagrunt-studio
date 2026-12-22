package web

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/marimo"
	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

const welcomeNotebookName = "welcome_studio.py"

func (s *Server) marimoAvailable() bool {
	return s.cfg.MarimoEnabled && s.marimo != nil
}

func (s *Server) marimoStartupTimeout() time.Duration {
	if s.cfg.MarimoStartupTimeout > 0 {
		return s.cfg.MarimoStartupTimeout + 5*time.Second
	}
	return config.DefaultMarimoStartupTimeout + 5*time.Second
}

func (s *Server) setHXTrigger(w http.ResponseWriter, payload map[string]any) {
	if raw, err := json.Marshal(payload); err == nil {
		w.Header().Set("HX-Trigger", string(raw))
	}
}

func (s *Server) toSyncedDatasetRefs(items []worker.SyncedDataset) []sqlgen.SyncedDatasetRef {
	refs := make([]sqlgen.SyncedDatasetRef, 0, len(items))
	for _, it := range items {
		refs = append(refs, sqlgen.SyncedDatasetRef{
			ShortTable:   it.ShortTable,
			SchemaName:   it.SchemaName,
			TableName:    it.TableName,
			RelativePath: it.RelativePath,
			RowCount:     it.RowCount,
		})
	}
	return refs
}

func (s *Server) syncNotebooksBestEffort(ctx context.Context) []worker.SyncedDataset {
	syncCtx, cancel := context.WithTimeout(ctx, s.cfg.IngestTimeout)
	defer cancel()
	resp, err := s.worker.SyncDatasetsParquet(syncCtx)
	if err != nil {
		s.logger.Warn("best-effort notebook dataset sync failed", "err", err)
		return nil
	}
	return resp.Datasets
}

func (s *Server) ensureNotebooksDir() (string, error) {
	dir := s.cfg.NotebooksDir
	if dir == "" {
		return "", fmt.Errorf("notebooks directory is not configured")
	}
	if err := config.EnsurePrivateDir(dir); err != nil {
		return "", err
	}
	return dir, nil
}

func writePrivateNotebookFile(dir, filename, content string) error {
	if filename == "" || strings.ContainsAny(filename, `/\`) || filename == "." || filename == ".." {
		return fmt.Errorf("invalid notebook filename")
	}
	dest := filepath.Join(dir, filename)
	if info, err := os.Lstat(dest); err == nil && info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("refusing symlinked notebook path")
	}
	fd, err := syscall.Open(dest, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return err
	}
	f := os.NewFile(uintptr(fd), dest)
	_, writeErr := f.WriteString(content)
	closeErr := f.Close()
	if writeErr != nil {
		_ = os.Remove(dest)
		return writeErr
	}
	if closeErr != nil {
		_ = os.Remove(dest)
		return closeErr
	}
	_ = os.Chmod(dest, 0o600)
	return nil
}

func (s *Server) seedWelcomeNotebookIfEmpty(datasets []worker.SyncedDataset) error {
	dir, err := s.ensureNotebooksDir()
	if err != nil {
		return err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasSuffix(strings.ToLower(entry.Name()), ".py") {
			return nil
		}
	}
	content := sqlgen.BuildMarimoNotebook(s.toSyncedDatasetRefs(datasets), "")
	return writePrivateNotebookFile(dir, welcomeNotebookName, content)
}

func (s *Server) handleWorkspaceNotebooks(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	synced := s.syncNotebooksBestEffort(r.Context())
	if err := s.seedWelcomeNotebookIfEmpty(synced); err != nil {
		s.logger.Warn("could not seed welcome notebook", "err", err)
	}

	startCtx, cancel := context.WithTimeout(r.Context(), s.marimoStartupTimeout())
	defer cancel()
	if err := s.marimo.EnsureStarted(startCtx); err != nil {
		s.logger.Error("failed starting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	s.setHXTrigger(w, map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      marimo.BaseURL + "/",
			"navigate": false,
		},
	})
	s.render(w, r, http.StatusOK, ui.WorkspaceModeNav("notebooks", true))
}

func (s *Server) handleSyncNotebookDatasets(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()
	resp, err := s.worker.SyncDatasetsParquet(ctx)
	if err != nil {
		s.logger.Error("sync notebook datasets failed", "err", err)
		s.setToastTrigger(w, safeErrorMessage(err, "Could not sync tables to notebooks"), "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	label := "table"
	if resp.Count != 1 {
		label = "tables"
	}
	s.setToastTrigger(w, fmt.Sprintf("Synced %d %s to notebooks/_studio_data", resp.Count, label), "info", nil)
	w.WriteHeader(http.StatusOK)
}

func (s *Server) handleOpenSQLInMarimo(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	_ = r.ParseForm()
	sqlText := r.FormValue("sql")
	synced := s.syncNotebooksBestEffort(r.Context())

	dir, err := s.ensureNotebooksDir()
	if err != nil {
		s.logger.Error("notebooks dir unavailable", "err", err)
		s.setToastTrigger(w, "Notebooks directory unavailable", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	randBuf := make([]byte, 2)
	_, _ = rand.Read(randBuf)
	filename := fmt.Sprintf("studio_query_%s_%s.py", time.Now().UTC().Format("20060102_150405"), hex.EncodeToString(randBuf))
	content := sqlgen.BuildMarimoNotebook(s.toSyncedDatasetRefs(synced), sqlText)
	if err := writePrivateNotebookFile(dir, filename, content); err != nil {
		s.logger.Error("failed writing marimo notebook", "err", err)
		s.setToastTrigger(w, "Could not create notebook file", "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}

	startCtx, cancel := context.WithTimeout(r.Context(), s.marimoStartupTimeout())
	defer cancel()
	if err := s.marimo.EnsureStarted(startCtx); err != nil {
		s.logger.Error("failed starting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Notebook created, but notebook server failed to start", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	targetURL := marimo.BaseURL + "/?file=" + url.QueryEscape(filename)
	s.setToastTrigger(w, "Opened notebook "+filename, "info", map[string]any{
		"studio:show-notebooks": map[string]any{
			"url":      targetURL,
			"navigate": true,
		},
	})
	s.render(w, r, http.StatusOK, ui.WorkspaceModeNav("notebooks", true))
}

func (s *Server) handleRestartMarimo(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		s.setToastTrigger(w, "Notebooks are disabled (STUDIO_MARIMO_ENABLED=0)", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	startCtx, cancel := context.WithTimeout(r.Context(), s.marimoStartupTimeout())
	defer cancel()
	if err := s.marimo.Restart(startCtx); err != nil {
		s.logger.Error("failed restarting marimo sidecar", "err", err)
		s.setToastTrigger(w, "Could not restart notebook server", "error", nil)
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}

	s.setToastTrigger(w, "Marimo notebook server restarted", "info", map[string]any{
		"studio:reload-notebooks": map[string]string{
			"url": marimo.BaseURL + "/",
		},
	})
	w.WriteHeader(http.StatusOK)
}

func (s *Server) handleNotebooksProxy(w http.ResponseWriter, r *http.Request) {
	if !s.marimoAvailable() {
		http.Error(w, "Notebooks disabled", http.StatusNotFound)
		return
	}
	s.marimo.Handler().ServeHTTP(w, r)
}
