package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestResolveDatabaseURLReadsPassFile(t *testing.T) {
	dir := t.TempDir()
	passFile := filepath.Join(dir, "db.pass")
	if err := os.WriteFile(passFile, []byte("p@ss /word\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("DATABASE_URL", "")
	t.Setenv("DB_HOST", "db")
	t.Setenv("DB_PORT", "5432")
	t.Setenv("DB_USER", "user")
	t.Setenv("DB_NAME", "saviorbill")
	t.Setenv("DB_PASS_FILE", passFile)
	t.Setenv("DB_PASSWORD", "")
	t.Setenv("DB_PASS", "")

	got := resolveDatabaseURL()
	want := "postgresql://user:p%40ss+%2Fword@db:5432/saviorbill?sslmode=disable"
	if got != want {
		t.Fatalf("unexpected database url: %s", got)
	}
}

func TestResolveValkeyURLUsesDB(t *testing.T) {
	t.Setenv("VALKEY_URL", "")
	t.Setenv("VALKEY_HOST", "valkey")
	t.Setenv("VALKEY_PORT", "6379")
	t.Setenv("VALKEY_DB", "3")
	t.Setenv("VALKEY_PASSWORD", "")

	got := resolveValkeyURL()
	if got != "redis://valkey:6379/3" {
		t.Fatalf("unexpected valkey url: %s", got)
	}
}
