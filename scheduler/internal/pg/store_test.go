package pg

import (
	"strings"
	"testing"
)

func TestDispatchBatchSQLRequiresDueRunAt(t *testing.T) {
	if !strings.Contains(dispatchBatchSQL, "run_at <= now()") {
		t.Fatalf("dispatch SQL must not dispatch future tasks: %s", dispatchBatchSQL)
	}
}
