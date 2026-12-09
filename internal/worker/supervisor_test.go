package worker_test

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/worker"
)

func TestSupervisorStartsRealPythonWorkerAndShutsDownCleanly(t *testing.T) {
	workerDir, err := filepath.Abs("../../worker")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(workerDir, ".venv", "bin", "python")); err != nil {
		t.Skip("worker/.venv not present; skipping live supervisor integration test")
	}
	seedDir, err := filepath.Abs("../../seed")
	if err != nil {
		t.Fatal(err)
	}

	dataDir := t.TempDir()
	_ = os.Chmod(dataDir, 0o700)

	cfg := config.Config{
		Host:           "127.0.0.1",
		Port:           0,
		DataDir:        dataDir,
		WorkerDir:      workerDir,
		SeedDir:        seedDir,
		MaxUploadBytes: 10 * 1024 * 1024,
		QueryTimeout:   15 * time.Second,
		IngestTimeout:  30 * time.Second,
		StartupTimeout: 15 * time.Second,
	}

	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	sup := worker.NewSupervisor(cfg, logger)
	ctx := context.Background()

	client, err := sup.Start(ctx)
	if err != nil {
		t.Fatalf("supervisor start failed: %v", err)
	}
	defer sup.Stop()

	health, err := client.Health(ctx)
	if err != nil || health.Status != "ok" {
		t.Fatalf("expected healthy worker, got %+v err=%v", health, err)
	}

	datasets, err := client.ListDatasets(ctx)
	if err != nil {
		t.Fatalf("ListDatasets failed: %v", err)
	}
	if len(datasets) < 3 {
		t.Fatalf("expected seeded datasets, got %d", len(datasets))
	}

	q, err := client.RunQuery(ctx, worker.QueryRequest{
		SQL:   "SELECT COUNT(*) AS n FROM imported.raw_sales_data",
		Limit: 50,
	})
	if err != nil {
		t.Fatalf("RunQuery failed: %v", err)
	}
	if len(q.Statements) != 1 || q.Statements[0].Error != nil {
		t.Fatalf("unexpected query result: %+v", q)
	}
}
