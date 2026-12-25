package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/marimo"
	"github.com/pmgraham/datagrunt-studio/internal/web"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == "setup" {
		if err := runSetupCLI(); err != nil {
			slog.Error("setup failed", "err", err)
			os.Exit(1)
		}
		return
	}

	logger := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))

	cfg, err := config.Load()
	if err != nil {
		logger.Error("configuration error", "err", err)
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	var serverOpts []web.ServerOption
	if cfg.MarimoEnabled {
		marimoSup := marimo.NewSupervisor(cfg, logger)
		defer marimoSup.Stop()
		if cfg.MarimoPrewarm {
			marimoSup.Warmup(ctx)
		}
		serverOpts = append(serverOpts, web.WithMarimo(marimoSup))
	}

	sup := worker.NewSupervisor(cfg, logger)
	client, err := sup.Start(ctx)
	if err != nil {
		logger.Error("failed to start python worker", "err", err)
		os.Exit(1)
	}
	defer sup.Stop()

	studioHandler := web.NewServer(cfg, client, logger, serverOpts...)
	if cfg.MarimoEnabled && cfg.MarimoPrewarm {
		studioHandler.PrewarmNotebooks(ctx)
	}
	srv := &http.Server{
		Addr:              cfg.Addr(),
		Handler:           studioHandler,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		logger.Info("Datagrunt Studio listening", "url", "http://"+cfg.Addr())
		if serveErr := srv.ListenAndServe(); serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
			errCh <- serveErr
		}
		close(errCh)
	}()

	select {
	case <-ctx.Done():
		logger.Info("shutting down Datagrunt Studio")
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	case serveErr := <-errCh:
		if serveErr != nil {
			logger.Error("HTTP server error", "err", serveErr)
			os.Exit(1)
		}
	}
}
