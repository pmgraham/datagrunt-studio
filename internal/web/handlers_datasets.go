package web

import (
	"bytes"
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

func (s *Server) handleImportReset(w http.ResponseWriter, r *http.Request) {
	s.render(w, r, http.StatusOK, ui.ImportDropzone(""))
}

func (s *Server) handleStageFiles(w http.ResponseWriter, r *http.Request) {
	// Cap total multipart upload body cleanly before parsing.
	r.Body = http.MaxBytesReader(w, r.Body, s.cfg.MaxUploadBytes+1024*1024)
	if err := r.ParseMultipartForm(8 << 20); err != nil {
		s.render(w, r, http.StatusBadRequest, ui.ImportDropzone("Upload exceeds size limit or is malformed."))
		return
	}
	defer func() {
		if r.MultipartForm != nil {
			_ = r.MultipartForm.RemoveAll()
		}
	}()

	headers := r.MultipartForm.File["files"]
	if len(headers) == 0 {
		s.render(w, r, http.StatusBadRequest, ui.ImportDropzone("Select at least one CSV, TSV, Excel, or Parquet file."))
		return
	}

	parts := make([]worker.UploadPart, 0, len(headers))
	closers := make([]io.Closer, 0, len(headers))
	defer func() {
		for _, c := range closers {
			_ = c.Close()
		}
	}()

	for _, fh := range headers {
		cleanName := security.SanitizeFilename(fh.Filename)
		file, err := fh.Open()
		if err != nil {
			s.render(w, r, http.StatusBadRequest, ui.ImportDropzone("Could not read uploaded file."))
			return
		}
		closers = append(closers, file)

		head := make([]byte, 512)
		n, readErr := io.ReadFull(file, head)
		if readErr != nil && readErr != io.EOF && readErr != io.ErrUnexpectedEOF {
			s.render(w, r, http.StatusBadRequest, ui.ImportDropzone("Could not inspect uploaded file."))
			return
		}
		head = head[:n]
		if err := security.ValidateUpload(cleanName, head); err != nil {
			s.render(w, r, http.StatusBadRequest, ui.ImportDropzone(err.Error()))
			return
		}
		parts = append(parts, worker.UploadPart{
			Filename: cleanName,
			Reader:   io.MultiReader(bytes.NewReader(head), file),
		})
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()

	staged, err := s.worker.StageFiles(ctx, parts)
	if err != nil {
		s.logger.Error("stage files failed", "err", err)
		s.render(w, r, http.StatusBadRequest, ui.ImportDropzone(safeErrorMessage(err, "Could not preview uploaded file.")))
		return
	}
	s.render(w, r, http.StatusOK, ui.ImportStagedPreview(staged))
}

func (s *Server) handlePreviewStaged(w http.ResponseWriter, r *http.Request) {
	stagedID := r.PathValue("id")
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	idx := r.FormValue("idx")
	skipRows, _ := strconv.Atoi(r.FormValue("skip_rows_" + idx))
	if skipRows < 0 {
		skipRows = 0
	}
	hasHeader := true
	if _, hasSkip := r.Form["skip_rows_"+idx]; hasSkip {
		hasHeader = r.FormValue("has_header_"+idx) == "true"
	} else if _, explicit := r.Form["has_header_"+idx]; explicit {
		hasHeader = r.FormValue("has_header_"+idx) == "true"
	}
	normalize := r.FormValue("normalize_"+idx) == "true"

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	prev, err := s.worker.PreviewStaged(ctx, stagedID, worker.StagedPreviewRequest{
		SkipRows:  skipRows,
		HasHeader: hasHeader,
	})
	if err != nil {
		s.render(w, r, http.StatusBadRequest, ui.StagedPreviewTable([]string{"Error"}, [][]string{{safeErrorMessage(err, "Preview failed")}}))
		return
	}
	cols := ui.SelectPreviewColumns(prev.Columns, prev.ColumnsNormalized, normalize)
	s.render(w, r, http.StatusOK, ui.StagedPreviewTable(cols, prev.Rows))
}

func (s *Server) handleConfirmImport(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	stagedIDs := r.PostForm["staged_id"]
	filenames := r.PostForm["filename"]
	if len(stagedIDs) == 0 || len(stagedIDs) != len(filenames) {
		s.setToastTrigger(w, "No staged files to import", "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	items := make([]worker.ConfirmItem, 0, len(stagedIDs))
	for i := range stagedIDs {
		idx := strconv.Itoa(i)
		skipRows, _ := strconv.Atoi(r.PostFormValue("skip_rows_" + idx))
		hasHeader := r.PostFormValue("has_header_"+idx) != "" || r.PostFormValue("skip_rows_"+idx) == ""
		if _, exists := r.PostForm["skip_rows_"+idx]; exists {
			hasHeader = r.PostFormValue("has_header_"+idx) == "true"
		}
		items = append(items, worker.ConfirmItem{
			StagedID:         stagedIDs[i],
			Filename:         security.SanitizeFilename(filenames[i]),
			Sheets:           r.PostForm["sheets_"+idx],
			NormalizeColumns: r.PostFormValue("normalize_"+idx) == "true",
			ForceText:        r.PostFormValue("force_text_"+idx) == "true",
			SchemaName:       "imported",
			SkipRows:         max(0, skipRows),
			HasHeader:        hasHeader,
		})
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()

	res, err := s.worker.ConfirmImport(ctx, items)
	if err != nil {
		s.logger.Error("confirm import failed", "err", err)
		s.setToastTrigger(w, safeErrorMessage(err, "Import failed"), "error", nil)
		s.render(w, r, http.StatusBadRequest, ui.ResultsPanel(ui.ResultsVM{ErrorMessage: safeErrorMessage(err, "Import failed")}))
		return
	}
	s.syncNotebooksIfEnabled(ctx)

	activeID := ""
	var selected *worker.Dataset
	if len(res.ImportedIDs) > 0 {
		activeID = res.ImportedIDs[0]
		for i := range res.Datasets {
			if res.Datasets[i].ID == activeID {
				selected = &res.Datasets[i]
				break
			}
		}
	}

	comps := []templ.Component{
		ui.DatasetRail(res.Datasets, activeID, true),
	}
	resultsVM := ui.ResultsVM{
		Limit:         defaultPageSize,
		StatusMessage: fmt.Sprintf("Imported %d table(s)", len(res.ImportedIDs)),
	}
	if selected != nil {
		sql := "SELECT *\nFROM " + sqlgen.QuoteIdent(selected.ShortTable)
		comps = append(comps, ui.SQLSyncOOB(sql))
		if page, pageErr := s.worker.PageQuery(ctx, worker.PageRequest{
			SQL:           sql,
			Offset:        0,
			Limit:         defaultPageSize,
			SortDirection: "asc",
		}); pageErr == nil {
			resultsVM = ui.ResultsVM{
				SQL:           sql,
				Columns:       page.Columns,
				ColumnTypes:   page.ColumnTypes,
				Rows:          page.Rows,
				Total:         page.Total,
				Offset:        page.Offset,
				Limit:         page.Limit,
				DurationMS:    page.DurationMS,
				HasResultSet:  true,
				StatusMessage: fmt.Sprintf("Imported %s", selected.Name),
				ExportName:    strings.TrimSuffix(selected.Name, ".csv"),
				SortDirection: "asc",
			}
		}
	}
	comps = append([]templ.Component{ui.ResultsPanel(resultsVM)}, comps...)
	s.setToastTrigger(w, fmt.Sprintf("Imported %d dataset(s)", len(res.ImportedIDs)), "info", map[string]any{
		"studio:close-import": true,
	})
	s.render(w, r, http.StatusOK, comps...)
}

func (s *Server) handleSelectDataset(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	datasets, err := s.worker.ListDatasets(ctx)
	if err != nil {
		http.Error(w, "Could not list datasets", http.StatusInternalServerError)
		return
	}
	var target *worker.Dataset
	for i := range datasets {
		if datasets[i].ID == id {
			target = &datasets[i]
			break
		}
	}
	if target == nil {
		http.Error(w, "Dataset not found", http.StatusNotFound)
		return
	}

	sql := "SELECT *\nFROM " + sqlgen.QuoteIdent(target.ShortTable)
	page, err := s.worker.PageQuery(ctx, worker.PageRequest{
		SQL:           sql,
		Offset:        0,
		Limit:         defaultPageSize,
		SortDirection: "asc",
	})
	if err != nil {
		s.render(w, r, http.StatusOK,
			ui.ResultsPanel(ui.ResultsVM{ErrorMessage: safeErrorMessage(err, "Could not preview dataset")}),
			ui.DatasetRail(datasets, target.ID, true),
			ui.SQLSyncOOB(sql),
		)
		return
	}

	s.render(w, r, http.StatusOK,
		ui.ResultsPanel(ui.ResultsVM{
			SQL:           sql,
			Columns:       page.Columns,
			ColumnTypes:   page.ColumnTypes,
			Rows:          page.Rows,
			Total:         page.Total,
			Offset:        page.Offset,
			Limit:         page.Limit,
			DurationMS:    page.DurationMS,
			HasResultSet:  true,
			ExportName:    target.Name,
			SortDirection: "asc",
		}),
		ui.DatasetRail(datasets, target.ID, true),
		ui.SQLSyncOOB(sql),
	)
}

func (s *Server) handleDeleteDataset(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	datasets, err := s.worker.DeleteDataset(ctx, id)
	if err != nil {
		s.setToastTrigger(w, safeErrorMessage(err, "Could not delete dataset"), "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	s.syncNotebooksIfEnabled(ctx)
	s.setToastTrigger(w, "Dataset dropped", "info", nil)
	s.render(w, r, http.StatusOK, ui.DatasetRail(datasets, "", false))
}

func (s *Server) handleCastColumn(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	col := r.PostFormValue("column")
	targetType := r.PostFormValue("type")
	lenient := r.PostFormValue("lenient") == "true"

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	res, err := s.worker.CastColumn(ctx, id, worker.CastRequest{
		Column:  col,
		Type:    targetType,
		Lenient: lenient,
	})
	if err != nil {
		s.setToastTrigger(w, safeErrorMessage(err, "Cast failed"), "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	s.syncNotebooksIfEnabled(ctx)
	msg := fmt.Sprintf("Cast %s to %s", col, targetType)
	if res.NulledCount > 0 {
		msg = fmt.Sprintf("Cast %s to %s (%d value(s) nulled)", col, targetType, res.NulledCount)
	}
	s.setToastTrigger(w, msg, "info", nil)
	s.render(w, r, http.StatusOK, ui.DatasetRail(res.Datasets, id, false))
}
