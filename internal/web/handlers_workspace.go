package web

import (
	"context"
	"encoding/json"
	"net/http"

	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
)

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	info, err := s.worker.Health(ctx)
	if err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = json.NewEncoder(w).Encode(map[string]string{"status": "degraded"})
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(info)
}

func (s *Server) handleHome(w http.ResponseWriter, r *http.Request) {
	vm, err := s.buildPageVM(r.Context())
	if err != nil {
		s.logger.Error("failed loading workspace", "err", err)
		http.Error(w, "Datagrunt worker unavailable", http.StatusServiceUnavailable)
		return
	}
	s.render(w, r, http.StatusOK, ui.StudioPage(vm))
}

func (s *Server) handleSessionReset(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()

	if _, err := s.worker.ResetSession(ctx); err != nil {
		s.logger.Error("session reset failed", "err", err)
		s.setToastTrigger(w, safeErrorMessage(err, "Session reset failed"), "error", nil)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	s.syncNotebooksIfEnabled(ctx)
	vm, err := s.buildPageVM(ctx)
	if err != nil {
		http.Error(w, "Failed to reload workspace after reset", http.StatusInternalServerError)
		return
	}
	s.setToastTrigger(w, "Session reset to sample datasets", "info", map[string]any{"studio:hide-notebooks": true})
	s.render(w, r, http.StatusOK, ui.WorkspaceMain(vm), ui.WorkspaceModeNav("tabular", true))
}

func (s *Server) handleWorkbenchTab(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	tab := r.URL.Query().Get("tab")
	switch tab {
	case "sql", "clean", "join", "python":
	default:
		tab = "sql"
	}
	sqlText := r.URL.Query().Get("sql")
	datasets, err := s.worker.ListDatasets(ctx)
	if err != nil {
		s.logger.Error("list datasets for tab failed", "err", err)
		http.Error(w, "Could not load datasets", http.StatusInternalServerError)
		return
	}

	vm := ui.WorkbenchVM{
		ActiveTab: tab,
		SQL:       sqlText,
		Datasets:  datasets,
		CastTypes: sqlgen.ValidCastTypes,
	}
	if len(datasets) > 0 {
		vm.CleanTable = datasets[0].ShortTable
		vm.JoinLeft = datasets[0].ShortTable
		if len(datasets) > 1 {
			vm.JoinRight = datasets[1].ShortTable
		} else {
			vm.JoinRight = datasets[0].ShortTable
		}
	}
	if tab == "python" {
		vm.PythonCode = sqlgen.BuildPythonSnippet(toDatasetRefs(datasets), sqlText)
	}
	s.render(w, r, http.StatusOK, ui.WorkbenchPanel(vm))
}
