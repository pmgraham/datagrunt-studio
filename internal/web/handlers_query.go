package web

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/a-h/templ"
	"github.com/pmgraham/datagrunt-studio/internal/security"
	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

func (s *Server) handleRunQuery(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	sqlText := strings.TrimSpace(r.PostFormValue("sql"))
	if sqlText == "" {
		s.render(w, r, http.StatusOK, ui.ResultsPanel(ui.ResultsVM{ErrorMessage: "Enter a SQL statement to run."}))
		return
	}
	var materializeAs *string
	if mat := strings.TrimSpace(r.PostFormValue("materialize_as")); mat != "" {
		materializeAs = &mat
	}

	s.executeAndRenderSQL(w, r, sqlText, materializeAs, false)
}

func (s *Server) handleRunClean(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	table := strings.TrimSpace(r.PostFormValue("table"))
	ops := r.PostForm["op"]
	cols := r.PostForm["column"]
	vals := r.PostForm["value"]
	casts := r.PostForm["cast_type"]

	steps := make([]sqlgen.CleanStep, 0, len(ops))
	for i, op := range ops {
		col := sliceAt(cols, i)
		val := sliceAt(vals, i)
		step := sqlgen.CleanStep{
			Op:       op,
			Column:   col,
			Value:    val,
			NewName:  val,
			CastType: sliceAt(casts, i),
		}
		if op != "deduplicate" && strings.TrimSpace(col) == "" {
			continue
		}
		steps = append(steps, step)
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	colTypes := make(map[string]string)
	if datasets, err := s.worker.ListDatasets(ctx); err == nil {
		for _, ds := range datasets {
			if ds.ShortTable == table {
				for _, c := range ds.Columns {
					colTypes[c.Name] = c.Type
				}
				break
			}
		}
	}

	sqlText, err := sqlgen.BuildCleanSQL(table, steps, colTypes)
	if err != nil {
		s.render(w, r, http.StatusOK, ui.ResultsPanel(ui.ResultsVM{ErrorMessage: err.Error()}))
		return
	}
	s.executeAndRenderSQL(w, r, sqlText, nil, true)
}

func (s *Server) handleRunJoin(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	sqlText, err := sqlgen.BuildJoinSQL(sqlgen.JoinSpec{
		LeftTable:  r.PostFormValue("left_table"),
		RightTable: r.PostFormValue("right_table"),
		JoinType:   r.PostFormValue("join_type"),
		LeftKey:    r.PostFormValue("left_key"),
		RightKey:   r.PostFormValue("right_key"),
	})
	if err != nil {
		s.render(w, r, http.StatusOK, ui.ResultsPanel(ui.ResultsVM{ErrorMessage: err.Error()}))
		return
	}
	s.executeAndRenderSQL(w, r, sqlText, nil, true)
}

func (s *Server) executeAndRenderSQL(w http.ResponseWriter, r *http.Request, sqlText string, materializeAs *string, syncEditor bool) {
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	qRes, err := s.worker.RunQuery(ctx, worker.QueryRequest{
		SQL:           sqlText,
		Limit:         defaultPageSize,
		MaterializeAs: materializeAs,
	})
	if err != nil {
		s.render(w, r, http.StatusOK, ui.ResultsPanel(ui.ResultsVM{
			SQL:          sqlText,
			ErrorMessage: safeErrorMessage(err, "Query execution failed"),
		}))
		return
	}

	comps := make([]templ.Component, 0, 3)
	statusMsg := ""
	activeID := ""
	if qRes.Materialized != nil {
		activeID = qRes.Materialized.ID
		statusMsg = fmt.Sprintf("Saved as %s", qRes.Materialized.ShortTable)
		s.setToastTrigger(w, statusMsg, "info", nil)
	}

	// Find last statement or first error.
	var lastResult *worker.QueryStatement
	for i := range qRes.Statements {
		st := &qRes.Statements[i]
		if st.Error != nil {
			detail := *st.Error
			if st.Detail != nil && *st.Detail != "" {
				detail = *st.Detail
			}
			comps = append(comps, ui.ResultsPanel(ui.ResultsVM{SQL: sqlText, ErrorMessage: detail}))
			comps = append(comps, ui.DatasetRail(qRes.Datasets, activeID, true))
			s.render(w, r, http.StatusOK, comps...)
			return
		}
		if st.HasResultSet {
			lastResult = st
		}
	}

	if lastResult == nil {
		if statusMsg == "" {
			statusMsg = fmt.Sprintf("Executed %d statement(s)", len(qRes.Statements))
		}
		comps = append(comps, ui.ResultsPanel(ui.ResultsVM{
			SQL:           sqlText,
			DurationMS:    qRes.DurationMS,
			StatusMessage: statusMsg,
			HasResultSet:  false,
		}))
		comps = append(comps, ui.DatasetRail(qRes.Datasets, activeID, true))
		s.render(w, r, http.StatusOK, comps...)
		return
	}

	// Page the final SELECT statement so total row count, sorting, and filtering work immediately.
	page, pageErr := s.worker.PageQuery(ctx, worker.PageRequest{
		SQL:           lastResult.Statement,
		Offset:        0,
		Limit:         defaultPageSize,
		SortDirection: "asc",
	})
	if pageErr != nil {
		comps = append(comps, ui.ResultsPanel(ui.ResultsVM{
			SQL:           lastResult.Statement,
			Columns:       lastResult.Columns,
			ColumnTypes:   lastResult.ColumnTypes,
			Rows:          lastResult.Rows,
			Total:         len(lastResult.Rows),
			Offset:        0,
			Limit:         defaultPageSize,
			DurationMS:    qRes.DurationMS,
			StatusMessage: statusMsg,
			HasResultSet:  true,
			ExportName:    "query_export",
			SortDirection: "asc",
		}))
	} else {
		comps = append(comps, ui.ResultsPanel(ui.ResultsVM{
			SQL:           lastResult.Statement,
			Columns:       page.Columns,
			ColumnTypes:   page.ColumnTypes,
			Rows:          page.Rows,
			Total:         page.Total,
			Offset:        page.Offset,
			Limit:         page.Limit,
			DurationMS:    qRes.DurationMS,
			StatusMessage: statusMsg,
			HasResultSet:  true,
			ExportName:    "query_export",
			SortDirection: "asc",
		}))
	}
	comps = append(comps, ui.DatasetRail(qRes.Datasets, activeID, true))
	if syncEditor {
		comps = append(comps, ui.SQLSyncOOB(sqlText))
	}
	s.render(w, r, http.StatusOK, comps...)
}

func (s *Server) handlePageQuery(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	sqlText := strings.TrimSpace(r.PostFormValue("sql"))
	if sqlText == "" {
		s.render(w, r, http.StatusOK, ui.ResultsPanel(ui.ResultsVM{ErrorMessage: "Missing SQL statement for pagination."}))
		return
	}
	offset, _ := strconv.Atoi(r.PostFormValue("offset"))
	if offset < 0 {
		offset = 0
	}
	limit, _ := strconv.Atoi(r.PostFormValue("limit"))
	if limit <= 0 || limit > 200 {
		limit = defaultPageSize
	}
	searchText := strings.TrimSpace(r.PostFormValue("search"))
	var searchPtr *string
	if searchText != "" {
		searchPtr = &searchText
	}
	sortCol := strings.TrimSpace(r.PostFormValue("sort_column"))
	var sortPtr *string
	if sortCol != "" {
		sortPtr = &sortCol
	}
	sortDir := strings.ToLower(strings.TrimSpace(r.PostFormValue("sort_direction")))
	if sortDir != "desc" {
		sortDir = "asc"
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	page, err := s.worker.PageQuery(ctx, worker.PageRequest{
		SQL:           sqlText,
		Offset:        offset,
		Limit:         limit,
		Search:        searchPtr,
		SortColumn:    sortPtr,
		SortDirection: sortDir,
	})
	partialTarget := r.Header.Get("HX-Target") == "results-table-container"
	if err != nil {
		errVM := ui.ResultsVM{
			SQL:          sqlText,
			ErrorMessage: safeErrorMessage(err, "Could not page query results"),
		}
		if partialTarget {
			s.render(w, r, http.StatusOK, ui.ResultsTableArea(errVM))
		} else {
			s.render(w, r, http.StatusOK, ui.ResultsPanel(errVM))
		}
		return
	}

	vm := ui.ResultsVM{
		SQL:           sqlText,
		Columns:       page.Columns,
		ColumnTypes:   page.ColumnTypes,
		Rows:          page.Rows,
		Total:         page.Total,
		Offset:        page.Offset,
		Limit:         page.Limit,
		Search:        searchText,
		SortColumn:    sortCol,
		SortDirection: sortDir,
		DurationMS:    page.DurationMS,
		HasResultSet:  true,
		ExportName:    "query_export",
	}
	if partialTarget {
		// Swap only the table body + OOB meta/pager/sort inputs so the live
		// search input never loses focus or drops keystrokes while typing.
		s.render(w, r, http.StatusOK,
			ui.ResultsTableArea(vm),
			ui.ResultsMeta(vm, true),
			ui.ResultsPager(vm, true),
			ui.ResultsSortFields(vm, true),
		)
		return
	}
	s.render(w, r, http.StatusOK, ui.ResultsPanel(vm))
}

func (s *Server) handleExport(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	format := strings.ToLower(strings.TrimSpace(r.PostFormValue("format")))
	switch format {
	case "csv", "parquet", "json":
	default:
		http.Error(w, "unsupported export format", http.StatusBadRequest)
		return
	}
	sqlText := strings.TrimSpace(r.PostFormValue("sql"))
	if sqlText == "" {
		http.Error(w, "sql is required for export", http.StatusBadRequest)
		return
	}
	filename := security.SanitizeFilename(r.PostFormValue("filename"))
	if filename == "" || filename == "upload.csv" {
		filename = "query_export"
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()

	stream, err := s.worker.Export(ctx, worker.ExportRequest{
		SQL:      &sqlText,
		Format:   format,
		Filename: filename,
	})
	if err != nil {
		s.logger.Error("export failed", "err", err)
		http.Error(w, safeErrorMessage(err, "Export failed"), http.StatusBadRequest)
		return
	}
	defer stream.Body.Close()

	ct := stream.ContentType
	if ct == "" {
		ct = "application/octet-stream"
	}
	w.Header().Set("Content-Type", ct)
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"`, security.SanitizeFilename(stream.Filename)))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, stream.Body)
}

func sliceAt(s []string, idx int) string {
	if idx >= 0 && idx < len(s) {
		return s[idx]
	}
	return ""
}
