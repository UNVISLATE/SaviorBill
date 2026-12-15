package valkey

import (
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestSignFieldsMatchesPythonContract(t *testing.T) {
	now := time.Unix(1700000000, 0).UTC()
	signed := SignFields("secret-key", map[string]string{
		"task_id":   "42",
		"task_kind": "svc_expire",
	}, now)

	if signed["ts"] != "1700000000" {
		t.Fatalf("unexpected ts: %s", signed["ts"])
	}
	if len(signed["sig"]) != 64 {
		t.Fatalf("expected 64-char sha256 hex sig, got %q", signed["sig"])
	}

	// Без ключа подпись отключена
	unsigned := SignFields("", map[string]string{"task_id": "1"}, now)
	if _, ok := unsigned["sig"]; ok {
		t.Fatalf("did not expect sig when key is empty")
	}
}

func TestBacklogFromGroupUsesLagAndPendingNotXLEN(t *testing.T) {
	// Большая история stream'а (xlen=10000), но всё прочитано и подтверждено.
	group := &redis.XInfoGroup{Name: "billingexecutors", EntriesRead: 10000, Lag: 0, Pending: 0}
	if got := backlogFromGroup(group, 10000); got != 0 {
		t.Fatalf("expected zero backlog for drained group, got %d", got)
	}

	// Недоставленные + доставленные, но не ack.
	group = &redis.XInfoGroup{Name: "billingexecutors", EntriesRead: 3000, Lag: 40, Pending: 5}
	if got := backlogFromGroup(group, 10000); got != 45 {
		t.Fatalf("expected lag+pending=45, got %d", got)
	}

	// Недоступный lag (<0): не возвращаемся к XLEN как backlog, а оцениваем
	// по entries_read и pending.
	group = &redis.XInfoGroup{Name: "billingexecutors", EntriesRead: 9990, Lag: -1, Pending: 3}
	if got := backlogFromGroup(group, 10000); got != 13 {
		t.Fatalf("expected fallback pending+undelivered=13, got %d", got)
	}
}
