package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"golang.org/x/term"

	"github.com/pmgraham/datagrunt-studio/internal/config"
	"github.com/pmgraham/datagrunt-studio/internal/secrets"
)

func runSetupCLI() error {
	cfg, err := config.Load()
	if err != nil {
		return err
	}
	store := secrets.NewStore(cfg.SecretsDir)
	reader := bufio.NewReader(os.Stdin)

	fmt.Println("Datagrunt Studio — Provider API Key Setup")
	fmt.Printf("Private credentials file (chmod 0600, outside Git): %s\n\n", store.DisplayPath())
	fmt.Println("Press Enter to keep the current value, or type 'clear' to remove a saved entry.")
	fmt.Println()

	for _, st := range store.Statuses() {
		statusText := "not set"
		switch st.Source {
		case "env":
			statusText = fmt.Sprintf("process env (%s)", st.Hint)
		case "file":
			statusText = fmt.Sprintf("saved (%s)", st.Hint)
		case "default":
			statusText = fmt.Sprintf("default (%s)", st.Hint)
		}

		if st.IsSecret {
			fmt.Printf("%s [%s] (%s): ", st.Label, st.EnvVar, statusText)
			val, readErr := readHiddenLine(reader)
			fmt.Println()
			if readErr != nil {
				return readErr
			}
			val = strings.TrimSpace(val)
			if val == "" {
				continue
			}
			if strings.EqualFold(val, "clear") {
				if err := store.Delete(st.ID); err != nil {
					return err
				}
				fmt.Printf("  Removed saved %s.\n", st.EnvVar)
				continue
			}
			if err := store.Set(st.ID, val); err != nil {
				fmt.Printf("  Skipped (%v)\n", err)
				continue
			}
			fmt.Printf("  Saved %s (%s).\n", st.EnvVar, secrets.MaskSecret(val))
		} else {
			fmt.Printf("%s [%s] (%s): ", st.Label, st.EnvVar, statusText)
			line, readErr := reader.ReadString('\n')
			if readErr != nil && len(line) == 0 {
				return readErr
			}
			val := strings.TrimSpace(line)
			if val == "" {
				continue
			}
			if strings.EqualFold(val, "clear") {
				if err := store.Delete(st.ID); err != nil {
					return err
				}
				fmt.Printf("  Reset %s to default.\n", st.EnvVar)
				continue
			}
			if err := store.Set(st.ID, val); err != nil {
				fmt.Printf("  Skipped (%v)\n", err)
				continue
			}
			fmt.Printf("  Saved %s.\n", st.EnvVar)
		}
	}

	fmt.Print("\nRun live connection tests for configured providers? [Y/n]: ")
	ans, _ := reader.ReadString('\n')
	ans = strings.TrimSpace(strings.ToLower(ans))
	if ans == "" || ans == "y" || ans == "yes" {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		fmt.Println()
		for _, st := range store.Statuses() {
			if !st.Configured {
				continue
			}
			res := store.TestProvider(ctx, st.ID)
			mark := "FAIL"
			if res.OK {
				mark = "OK  "
			}
			fmt.Printf("  [%s] %-16s %s\n", mark, st.Label, res.Message)
		}
	}
	fmt.Println("\nSetup complete. Keys are active immediately on next launch (or reload).")
	return nil
}

// readHiddenLine reads a secret from stdin with terminal echo disabled via
// golang.org/x/term when connected to a TTY, restoring terminal state on
// SIGINT/SIGTERM and failing closed if echo cannot be disabled on a TTY.
func readHiddenLine(reader *bufio.Reader) (string, error) {
	fd := int(os.Stdin.Fd())
	fi, statErr := os.Stdin.Stat()
	isCharDevice := statErr == nil && (fi.Mode()&os.ModeCharDevice) != 0
	isTerm := term.IsTerminal(fd)

	if isCharDevice && !isTerm {
		return "", errors.New("stdin is a character device that does not support disabling terminal echo; refusing to read secret")
	}
	if isTerm {
		oldState, err := term.GetState(fd)
		if err != nil {
			return "", fmt.Errorf("cannot inspect terminal state to disable echo: %w", err)
		}
		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
		defer func() {
			signal.Stop(sigCh)
			_ = term.Restore(fd, oldState)
		}()

		type readResult struct {
			raw []byte
			err error
		}
		resCh := make(chan readResult, 1)
		go func() {
			raw, readErr := term.ReadPassword(fd)
			resCh <- readResult{raw: raw, err: readErr}
		}()

		select {
		case sig := <-sigCh:
			_ = term.Restore(fd, oldState)
			return "", fmt.Errorf("aborted by signal %s", sig)
		case res := <-resCh:
			_ = term.Restore(fd, oldState)
			if res.err != nil {
				return "", fmt.Errorf("failed to read secret with terminal echo disabled: %w", res.err)
			}
			return string(res.raw), nil
		}
	}

	line, readErr := reader.ReadString('\n')
	if readErr != nil && len(line) == 0 {
		return "", readErr
	}
	return strings.TrimRight(line, "\r\n"), nil
}
