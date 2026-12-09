package web

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/secrets"
	"github.com/pmgraham/datagrunt-studio/internal/security"
	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

var (
	pdfDocIDRe     = regexp.MustCompile(`^[0-9a-f]{32}$`)
	pdfFigureRe    = regexp.MustCompile(`^[a-zA-Z0-9._-]{1,128}$`)
	allowedPDFExps = map[string]bool{
		"markdown":    true,
		"json":        true,
		"jsonl":       true,
		"csv":         true,
		"parquet":     true,
		"bundle":      true,
		"page_images": true,
		"images":      true,
	}
	allowedPDFTabs = map[string]bool{
		"pages":       true,
		"markdown":    true,
		"json":        true,
		"tables":      true,
		"elements":    true,
		"figures":     true,
		"rationalize": true,
	}
)

func (s *Server) defaultPDFVM(docs []worker.PDFDocumentListItem, active *worker.PDFDocumentDetail, tab string, providers map[string]bool) ui.PDFWorkspaceVM {
	if !allowedPDFTabs[tab] {
		tab = "pages"
	}
	presets := ui.PDFPresets()
	defaultPreset := presets[0]
	tableName := ""
	if active != nil {
		stem := strings.TrimSuffix(active.Filename, filepath.Ext(active.Filename))
		tableName = stem + "_rationalized"
	}
	mergedProviders := make(map[string]bool, len(providers)+4)
	for k, v := range providers {
		mergedProviders[k] = v
	}
	for k, v := range s.secrets.ProviderMap() {
		if v {
			mergedProviders[k] = true
		}
	}
	var primaryModels []secrets.ModelOption
	if tab == "rationalize" {
		mCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		primaryModels = s.secrets.ListModels(mCtx, "gemini")
		cancel()
	} else {
		primaryModels = secrets.FallbackModels("gemini")
	}
	return ui.PDFWorkspaceVM{
		Documents:     docs,
		Active:        active,
		ActiveTab:     tab,
		Providers:     mergedProviders,
		SchemaName:    defaultPreset.SchemaName,
		Prompt:        defaultPreset.Prompt,
		TableName:     tableName,
		Provider:      "gemini",
		PrimaryModels: primaryModels,
		Fields:        defaultPreset.Fields,
	}
}

func (s *Server) handleWorkspaceTabular(w http.ResponseWriter, r *http.Request) {
	vm, err := s.buildPageVM(r.Context())
	if err != nil {
		s.logger.Error("switch to tabular failed", "err", err)
		http.Error(w, "Could not load tabular workspace.", http.StatusBadGateway)
		return
	}
	vm.WorkspaceMode = "tabular"
	s.render(w, r, http.StatusOK, ui.WorkspaceMain(vm), ui.WorkspaceModeNav("tabular", true))
}

func (s *Server) handleWorkspacePDF(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	listResp, err := s.worker.ListPDFs(ctx)
	if err != nil {
		s.logger.Error("switch to pdf failed", "err", err)
		http.Error(w, "Could not load PDF workspace.", http.StatusBadGateway)
		return
	}

	var active *worker.PDFDocumentDetail
	if len(listResp.Documents) > 0 {
		if detail, derr := s.worker.GetPDF(ctx, listResp.Documents[0].DocID); derr == nil {
			doc := detail.Document
			active = &doc
		}
	}

	pdfVM := s.defaultPDFVM(listResp.Documents, active, "pages", listResp.Providers)
	s.render(w, r, http.StatusOK, ui.PDFWorkspace(pdfVM), ui.WorkspaceModeNav("pdf", true))
}

func (s *Server) handleExtractPDF(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, s.cfg.MaxUploadBytes+2*1024*1024)
	if err := r.ParseMultipartForm(8 << 20); err != nil {
		pdfVM := s.defaultPDFVM(nil, nil, "pages", nil)
		pdfVM.ErrorMessage = "Upload failed or exceeded maximum file size."
		s.render(w, r, http.StatusBadRequest, ui.PDFDetailPanel(pdfVM))
		return
	}
	defer func() {
		if r.MultipartForm != nil {
			_ = r.MultipartForm.RemoveAll()
		}
	}()

	fh, header, err := r.FormFile("file")
	if err != nil {
		pdfVM := s.defaultPDFVM(nil, nil, "pages", nil)
		pdfVM.ErrorMessage = "Select a .pdf file to extract."
		s.render(w, r, http.StatusBadRequest, ui.PDFDetailPanel(pdfVM))
		return
	}
	defer fh.Close()

	cleanName := security.SanitizeFilename(header.Filename)
	head := make([]byte, 512)
	n, _ := io.ReadFull(fh, head)
	head = head[:n]
	if err := security.ValidatePDFUpload(cleanName, head); err != nil {
		pdfVM := s.defaultPDFVM(nil, nil, "pages", nil)
		pdfVM.ErrorMessage = err.Error()
		s.render(w, r, http.StatusBadRequest, ui.PDFDetailPanel(pdfVM))
		return
	}

	ocr := strings.TrimSpace(r.FormValue("ocr"))
	switch ocr {
	case "auto", "always", "never":
	default:
		ocr = "auto"
	}
	dpi, _ := strconv.Atoi(strings.TrimSpace(r.FormValue("dpi")))
	if dpi < 72 || dpi > 300 {
		dpi = 200
	}
	// Never log or store PDF passwords.
	password := r.FormValue("password")

	timeout := s.cfg.PDFTimeout
	if timeout <= 0 {
		timeout = configDefaultPDFTimeout
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	combined := io.MultiReader(bytes.NewReader(head), fh)
	resp, err := s.worker.ExtractPDF(ctx, worker.UploadPart{
		Filename: cleanName,
		Reader:   combined,
	}, worker.PDFExtractOptions{
		OCR:      ocr,
		DPI:      dpi,
		Password: password,
	})
	if err != nil {
		s.logger.Warn("pdf extract failed", "filename", cleanName, "err", err)
		pdfVM := s.defaultPDFVM(nil, nil, "pages", nil)
		pdfVM.ErrorMessage = safeErrorMessage(err, "Could not extract PDF document.")
		s.render(w, r, http.StatusBadRequest, ui.PDFDetailPanel(pdfVM))
		return
	}

	doc := resp.Document
	pdfVM := s.defaultPDFVM(resp.Documents, &doc, "pages", resp.Providers)
	s.setToastTrigger(w, fmt.Sprintf("Extracted %s (%d pages) into %s", doc.Filename, doc.PageCount, doc.ElementsTable), "info", nil)
	s.render(w, r, http.StatusOK,
		ui.PDFDetailPanel(pdfVM),
		ui.PDFRail(resp.Documents, doc.DocID, true),
	)
}

func (s *Server) handleSelectPDF(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		http.Error(w, "Invalid PDF document id.", http.StatusBadRequest)
		return
	}
	tab := r.URL.Query().Get("tab")
	if !allowedPDFTabs[tab] {
		tab = "pages"
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	detail, err := s.worker.GetPDF(ctx, docID)
	if err != nil {
		pdfVM := s.defaultPDFVM(nil, nil, "pages", nil)
		pdfVM.ErrorMessage = safeErrorMessage(err, "PDF document not found.")
		s.render(w, r, http.StatusNotFound, ui.PDFDetailPanel(pdfVM))
		return
	}
	doc := detail.Document
	pdfVM := s.defaultPDFVM(detail.Documents, &doc, tab, detail.Providers)
	s.render(w, r, http.StatusOK,
		ui.PDFDetailPanel(pdfVM),
		ui.PDFRail(detail.Documents, doc.DocID, true),
	)
}

func (s *Server) handleDeletePDF(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		http.Error(w, "Invalid PDF document id.", http.StatusBadRequest)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	resp, err := s.worker.DeletePDF(ctx, docID)
	if err != nil {
		s.setToastTrigger(w, safeErrorMessage(err, "Could not delete PDF document."), "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	var active *worker.PDFDocumentDetail
	if len(resp.Documents) > 0 {
		if detail, derr := s.worker.GetPDF(ctx, resp.Documents[0].DocID); derr == nil {
			d := detail.Document
			active = &d
		}
	}
	pdfVM := s.defaultPDFVM(resp.Documents, active, "pages", resp.Providers)
	activeID := ""
	if active != nil {
		activeID = active.DocID
	}
	s.setToastTrigger(w, "Removed PDF document from session.", "info", nil)
	s.render(w, r, http.StatusOK,
		ui.PDFDetailPanel(pdfVM),
		ui.PDFRail(resp.Documents, activeID, true),
	)
}

func (s *Server) handlePDFPageImage(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		http.Error(w, "Invalid PDF document id.", http.StatusBadRequest)
		return
	}
	pageNum, err := strconv.Atoi(r.PathValue("num"))
	if err != nil || pageNum < 1 || pageNum > 10000 {
		http.Error(w, "Invalid page number.", http.StatusBadRequest)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	stream, err := s.worker.FetchPDFPageImage(ctx, docID, pageNum)
	if err != nil {
		http.Error(w, "Page preview not found.", http.StatusNotFound)
		return
	}
	defer stream.Body.Close()

	w.Header().Set("Content-Type", "image/png")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.URL.Query().Get("download") == "1" {
		w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", fmt.Sprintf("page_%04d.png", pageNum)))
	}
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, stream.Body)
}

func (s *Server) handlePDFFigureImage(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	filename := r.PathValue("name")
	if !pdfDocIDRe.MatchString(docID) || !pdfFigureRe.MatchString(filename) || strings.Contains(filename, "..") {
		http.Error(w, "Invalid figure identifier.", http.StatusBadRequest)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
	defer cancel()

	stream, err := s.worker.FetchPDFFigureImage(ctx, docID, filename)
	if err != nil {
		http.Error(w, "Figure image not found.", http.StatusNotFound)
		return
	}
	defer stream.Body.Close()

	w.Header().Set("Content-Type", "image/png")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.URL.Query().Get("download") == "1" {
		safeName := security.SanitizeFilename(filename)
		w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", safeName))
	}
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, stream.Body)
}

func (s *Server) handleIngestPDFTable(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		http.Error(w, "Invalid PDF document id.", http.StatusBadRequest)
		return
	}
	idx, err := strconv.Atoi(r.PathValue("idx"))
	if err != nil || idx < 0 || idx > 5000 {
		http.Error(w, "Invalid table index.", http.StatusBadRequest)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.IngestTimeout)
	defer cancel()

	resp, err := s.worker.IngestPDFTable(ctx, docID, idx)
	if err != nil {
		s.setToastTrigger(w, safeErrorMessage(err, "Could not load table into DuckDB."), "error", nil)
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	s.setToastTrigger(w, fmt.Sprintf("Loaded table into DuckDB as %s (%d rows)", resp.Dataset.ShortTable, resp.Dataset.RowCount), "info", nil)
	w.WriteHeader(http.StatusNoContent)
}

func (s *Server) handleExportPDF(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		http.Error(w, "Invalid PDF document id.", http.StatusBadRequest)
		return
	}
	format := strings.TrimSpace(r.URL.Query().Get("format"))
	if !allowedPDFExps[format] {
		http.Error(w, "Unsupported PDF export format.", http.StatusBadRequest)
		return
	}

	timeout := s.cfg.PDFTimeout
	if timeout <= 0 {
		timeout = configDefaultPDFTimeout
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	stream, err := s.worker.ExportPDF(ctx, docID, format)
	if err != nil {
		http.Error(w, safeErrorMessage(err, "PDF export failed."), http.StatusBadRequest)
		return
	}
	defer stream.Body.Close()

	ct := stream.ContentType
	if ct == "" {
		ct = "application/octet-stream"
	}
	safeName := security.SanitizeFilename(stream.Filename)
	w.Header().Set("Content-Type", ct)
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", safeName))
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, stream.Body)
}

func (s *Server) handleRationalizePDF(w http.ResponseWriter, r *http.Request) {
	docID := r.PathValue("id")
	if !pdfDocIDRe.MatchString(docID) {
		s.render(w, r, http.StatusBadRequest, ui.PDFRationalizeError("Invalid PDF document id."))
		return
	}
	if err := r.ParseForm(); err != nil {
		s.render(w, r, http.StatusBadRequest, ui.PDFRationalizeError("Invalid form submission."))
		return
	}

	names := r.Form["field_name"]
	types := r.Form["field_type"]
	reqs := r.Form["field_required"]
	keys := r.Form["field_is_key"]
	descs := r.Form["field_description"]

	fields := make([]worker.SchemaField, 0, len(names))
	for i, rawName := range names {
		name := strings.TrimSpace(rawName)
		if name == "" {
			continue
		}
		ft := "str"
		if i < len(types) && strings.TrimSpace(types[i]) != "" {
			ft = strings.TrimSpace(types[i])
		}
		required := true
		if i < len(reqs) && reqs[i] == "false" {
			required = false
		}
		isKey := i < len(keys) && keys[i] == "true"
		desc := ""
		if i < len(descs) {
			desc = strings.TrimSpace(descs[i])
		}
		fields = append(fields, worker.SchemaField{
			Name:        name,
			FieldType:   ft,
			Required:    required,
			IsKey:       isKey,
			Description: desc,
		})
	}

	if len(fields) == 0 {
		s.render(w, r, http.StatusBadRequest, ui.PDFRationalizeError("Add at least one schema field before running rationalization."))
		return
	}

	req := worker.RationalizeRequest{
		SchemaName:        strings.TrimSpace(r.FormValue("schema_name")),
		Fields:            fields,
		Prompt:            strings.TrimSpace(r.FormValue("prompt")),
		Provider:          strings.TrimSpace(r.FormValue("provider")),
		Model:             strings.TrimSpace(r.FormValue("model")),
		APIKey:            strings.TrimSpace(r.FormValue("api_key")),
		BaseURL:           strings.TrimSpace(r.FormValue("base_url")),
		SecondaryProvider: strings.TrimSpace(r.FormValue("secondary_provider")),
		SecondaryModel:    strings.TrimSpace(r.FormValue("secondary_model")),
		SecondaryAPIKey:   strings.TrimSpace(r.FormValue("secondary_api_key")),
		SecondaryBaseURL:  strings.TrimSpace(r.FormValue("secondary_base_url")),
		Multimodal:        r.FormValue("multimodal") == "true",
		IncludeDisputed:   r.FormValue("include_disputed") == "true",
		ThinkingLevel:     strings.TrimSpace(r.FormValue("thinking_level")),
		TableName:         strings.TrimSpace(r.FormValue("table_name")),
	}
	if req.ThinkingLevel == "" {
		req.ThinkingLevel = "LOW"
	}
	if req.SchemaName == "" {
		req.SchemaName = "ExtractedRecord"
	}
	if req.Provider == "" {
		req.Provider = "gemini"
	}
	// Resolve saved credentials from private 0600 providers.env when not overridden inline.
	if req.Provider == "ollama" {
		if req.BaseURL == "" {
			if urlVal, _ := s.secrets.Resolve("ollama"); urlVal != "" {
				req.BaseURL = urlVal
			}
		}
	} else if req.APIKey == "" {
		if keyVal, _ := s.secrets.Resolve(req.Provider); keyVal != "" {
			req.APIKey = keyVal
		}
	}
	if req.SecondaryProvider != "" {
		if req.SecondaryProvider == "ollama" {
			if req.SecondaryBaseURL == "" {
				if urlVal, _ := s.secrets.Resolve("ollama"); urlVal != "" {
					req.SecondaryBaseURL = urlVal
				}
			}
		} else if req.SecondaryAPIKey == "" {
			if keyVal, _ := s.secrets.Resolve(req.SecondaryProvider); keyVal != "" {
				req.SecondaryAPIKey = keyVal
			}
		}
	}

	timeout := s.cfg.PDFTimeout
	if timeout <= 0 {
		timeout = configDefaultPDFTimeout
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	// Never log API keys from req!
	resp, err := s.worker.RationalizePDF(ctx, docID, req)
	if err != nil {
		s.logger.Warn("pdf rationalization failed", "doc_id", docID, "provider", req.Provider, "err", err)
		msg := safeErrorMessage(err, "Rationalization failed.")
		s.setToastTrigger(w, msg, "error", nil)
		s.render(w, r, http.StatusBadRequest, ui.PDFRationalizeError(msg))
		return
	}

	toastMsg := fmt.Sprintf("Rationalized %d records", resp.Result.RecordCount)
	if resp.Dataset != nil {
		toastMsg = fmt.Sprintf("Rationalized %d records into %s", resp.Result.RecordCount, resp.Dataset.ShortTable)
	}
	s.setToastTrigger(w, toastMsg, "info", nil)
	s.render(w, r, http.StatusOK,
		ui.PDFRationalizeResults(docID, resp.Result),
		ui.PDFRail(resp.Documents, docID, true),
	)
}

func (s *Server) handleOpenPDFTableInSQL(w http.ResponseWriter, r *http.Request) {
	targetTable := strings.TrimSpace(r.URL.Query().Get("table"))
	vm, err := s.buildPageVM(r.Context())
	if err != nil {
		http.Error(w, "Could not load tabular workspace.", http.StatusBadGateway)
		return
	}
	vm.WorkspaceMode = "tabular"

	if targetTable != "" {
		for _, ds := range vm.Datasets {
			if ds.ShortTable == targetTable || ds.Table == targetTable {
				vm.ActiveDatasetID = ds.ID
				sql := "SELECT *\nFROM " + sqlgen.QuoteIdent(ds.ShortTable)
				vm.Workbench.SQL = sql
				vm.Workbench.CleanTable = ds.ShortTable
				vm.Workbench.JoinLeft = ds.ShortTable
				qCtx, cancel := context.WithTimeout(r.Context(), s.cfg.QueryTimeout)
				page, pageErr := s.worker.PageQuery(qCtx, worker.PageRequest{
					SQL:           sql,
					Offset:        0,
					Limit:         defaultPageSize,
					SortDirection: "asc",
				})
				cancel()
				if pageErr == nil {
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
						ExportName:    ds.ShortTable,
						SortDirection: "asc",
					}
				}
				break
			}
		}
	}

	s.render(w, r, http.StatusOK, ui.WorkspaceMain(vm), ui.WorkspaceModeNav("tabular", true))
}
