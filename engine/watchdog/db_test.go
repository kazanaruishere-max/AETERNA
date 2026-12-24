// Package main
// Module: watchdog.db_test
// Responsibility: Unit tests for buildReadOnlyDSN relative path resolution and Windows URI safety.
// Owner: aeterna-risk
// Tier: A

package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuildReadOnlyDSNRelativePaths(t *testing.T) {
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}

	cases := []struct {
		name string
		in   string
	}{
		{name: "forward_slash_relative", in: "data/trading_fp_trial.db"},
		{name: "backslash_relative", in: `data\trading_fp_trial.db`},
		{name: "dot_prefix_relative", in: "./data/sub dir/trading.db"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dsn, dsnErr := buildReadOnlyDSN(tc.in)
			if dsnErr != nil {
				t.Fatalf("buildReadOnlyDSN(%q) unexpected error: %v", tc.in, dsnErr)
			}
			if !strings.HasPrefix(dsn, "file://") {
				t.Fatalf("expected file:// URI scheme, got %q", dsn)
			}
			if !strings.Contains(dsn, "mode=ro") || !strings.Contains(dsn, "query_only(true)") {
				t.Fatalf("expected read-only pragmas in DSN, got %q", dsn)
			}
			expectedBase := filepath.ToSlash(filepath.Clean(cwd))
			if len(expectedBase) >= 2 && expectedBase[1] == ':' {
				expectedBase = "/" + expectedBase
			}
			if !strings.Contains(dsn, strings.ReplaceAll(expectedBase, " ", "%20")) {
				t.Fatalf("expected DSN %q to resolve relative to cwd %q", dsn, expectedBase)
			}
		})
	}
}

func TestBuildReadOnlyDSNEmptyPathRejected(t *testing.T) {
	if _, err := buildReadOnlyDSN("   "); err == nil {
		t.Fatal("expected error for empty db path")
	}
}

func TestOpenReadOnlyWithRelativePath(t *testing.T) {
	dbPath, cleanup := createTestDB(t)
	defer cleanup()

	origWD, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	parentDir := filepath.Dir(dbPath)
	fileName := filepath.Base(dbPath)
	if err := os.Chdir(parentDir); err != nil {
		t.Fatalf("chdir %s: %v", parentDir, err)
	}
	defer func() {
		if chErr := os.Chdir(origWD); chErr != nil {
			t.Errorf("restore chdir %s: %v", origWD, chErr)
		}
	}()

	relForward := "./" + fileName
	roDB, err := OpenReadOnly(relForward)
	if err != nil {
		t.Fatalf("OpenReadOnly(%q) failed: %v", relForward, err)
	}
	defer roDB.Close()

	state, err := roDB.GetSystemState(context.Background())
	if err != nil {
		t.Fatalf("GetSystemState failed: %v", err)
	}
	if state.State != "NORMAL" {
		t.Fatalf("expected state NORMAL, got %q", state.State)
	}

	// Verify pure read-only enforcement on relative path.
	if err := roDB.ExecWriteTest(context.Background()); err == nil {
		t.Fatal("expected write error on read-only connection")
	}
}
