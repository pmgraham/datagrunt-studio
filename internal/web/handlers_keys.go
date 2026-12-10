package web

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/secrets"
	"github.com/pmgraham/datagrunt-studio/internal/ui"
)

const maxKeyFormBytes = 8 << 10

func (s *Server) keysModalVM(errMsg string) ui.KeysModalVM {
	return ui.KeysModalVM{
		Statuses:     s.secrets.Statuses(),
		FilePath:     s.secrets.DisplayPath(),
		ErrorMessage: errMsg,
		TestResults:  map[string]secrets.TestResult{},
	}
}

func (s *Server) handleGetKeysModal(w http.ResponseWriter, r *http.Request) {
	s.render(w, r, http.StatusOK, ui.KeysDialogBody(s.keysModalVM("")))
}

func (s *Server) handleSaveProviderKey(w http.ResponseWriter, r *http.Request) {
	provider := r.PathValue("provider")
	spec, ok := secrets.LookupSpec(provider)
	if !ok {
		s.render(w, r, http.StatusBadRequest, ui.KeysDialogBody(s.keysModalVM("Unsupported provider.")))
		return
	}
	if hasQuerySecretParam(r) {
		msg := "Secrets must be sent in the request body, not the URL query string."
		s.setToastTrigger(w, msg, "error", nil)
		s.render(w, r, http.StatusBadRequest, ui.KeysDialogBody(s.keysModalVM(msg)))
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxKeyFormBytes)
	if err := r.ParseForm(); err != nil {
		msg := "Invalid form submission."
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			msg = "Request body exceeds maximum allowed size."
		}
		s.render(w, r, http.StatusBadRequest, ui.KeysDialogBody(s.keysModalVM(msg)))
		return
	}

	// Never log r.PostFormValue("value")!
	rawVal := r.PostFormValue("value")
	if _, err := secrets.ValidateValue(spec.ID, rawVal); err != nil {
		s.setToastTrigger(w, err.Error(), "error", nil)
		s.render(w, r, http.StatusBadRequest, ui.KeysDialogBody(s.keysModalVM(err.Error())))
		return
	}
	if err := s.secrets.Set(spec.ID, rawVal); err != nil {
		s.logger.Warn("save provider credential failed", "provider", spec.ID, "err", err)
		msg := "Could not save credential to private 0600 credentials file."
		s.setToastTrigger(w, msg, "error", nil)
		s.render(w, r, http.StatusInternalServerError, ui.KeysDialogBody(s.keysModalVM(msg)))
		return
	}

	s.setToastTrigger(w, fmt.Sprintf("Saved %s to private 0600 credentials file (providers.json)", spec.EnvVar), "info", nil)
	s.render(w, r, http.StatusOK,
		ui.KeysDialogBody(s.keysModalVM("")),
		ui.APIKeysHeaderButton(s.secrets.ConfiguredSecretCount(), true),
	)
}

func (s *Server) handleDeleteProviderKey(w http.ResponseWriter, r *http.Request) {
	provider := r.PathValue("provider")
	spec, ok := secrets.LookupSpec(provider)
	if !ok {
		s.render(w, r, http.StatusBadRequest, ui.KeysDialogBody(s.keysModalVM("Unsupported provider.")))
		return
	}
	if err := s.secrets.Delete(spec.ID); err != nil {
		s.setToastTrigger(w, "Could not remove saved key.", "error", nil)
		s.render(w, r, http.StatusInternalServerError, ui.KeysDialogBody(s.keysModalVM("Could not remove saved key.")))
		return
	}

	s.setToastTrigger(w, fmt.Sprintf("Removed saved %s", spec.EnvVar), "info", nil)
	s.render(w, r, http.StatusOK,
		ui.KeysDialogBody(s.keysModalVM("")),
		ui.APIKeysHeaderButton(s.secrets.ConfiguredSecretCount(), true),
	)
}

func (s *Server) handleTestProviderKey(w http.ResponseWriter, r *http.Request) {
	provider := r.PathValue("provider")
	if _, ok := secrets.LookupSpec(provider); !ok {
		s.render(w, r, http.StatusBadRequest, ui.ProviderTestBadge(secrets.TestResult{
			Provider: provider,
			OK:       false,
			Message:  "Unsupported provider.",
		}))
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
	defer cancel()

	res := s.secrets.TestProvider(ctx, provider)
	s.render(w, r, http.StatusOK, ui.ProviderTestBadge(res))
}

func (s *Server) handleListModels(w http.ResponseWriter, r *http.Request) {
	field := r.URL.Query().Get("field")
	elemID := "rat-model"
	name := "model"
	provider := r.URL.Query().Get("provider")
	optional := false
	if field == "secondary_model" {
		elemID = "rat-model-2"
		name = "secondary_model"
		provider = r.URL.Query().Get("secondary_provider")
		optional = provider == ""
	}

	var models []secrets.ModelOption
	if provider != "" {
		ctx, cancel := context.WithTimeout(r.Context(), 6*time.Second)
		models = s.secrets.ListModels(ctx, provider)
		cancel()
	}
	s.render(w, r, http.StatusOK, ui.ModelSelect(elemID, name, models, "", optional))
}
