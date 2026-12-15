package valkey

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

type Bus struct {
	client     *redis.Client
	signingKey string
	stream     string
	group      string
	dlqStream  string
	instanceID string
	sampler    *procSampler
}

func NewBus(valkeyURL, signingKey, stream, group, dlqStream, instanceID string) (*Bus, error) {
	opts, err := redis.ParseURL(valkeyURL)
	if err != nil {
		return nil, fmt.Errorf("parse valkey url: %w", err)
	}
	client := redis.NewClient(opts)
	return &Bus{
		client:     client,
		signingKey: signingKey,
		stream:     stream,
		group:      group,
		dlqStream:  dlqStream,
		instanceID: instanceID,
		sampler:    newProcSampler(),
	}, nil
}

func (b *Bus) Close() error {
	return b.client.Close()
}

func (b *Bus) Ping(ctx context.Context) error {
	return b.client.Ping(ctx).Err()
}

// SignFields подписывает поля по контракту src/security/sec/bus_sign.py.
func SignFields(key string, fields map[string]string, now time.Time) map[string]string {
	out := make(map[string]string, len(fields)+2)
	for k, v := range fields {
		out[k] = v
	}
	if key == "" {
		return out
	}
	out["ts"] = strconv.FormatInt(now.Unix(), 10)

	keys := make([]string, 0, len(out))
	for k := range out {
		if k != "sig" {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)

	parts := make([]string, 0, len(keys))
	for _, k := range keys {
		parts = append(parts, k+"="+out[k])
	}
	canonical := strings.Join(parts, "\x1f")

	mac := hmac.New(sha256.New, []byte(key))
	mac.Write([]byte(canonical))
	out["sig"] = hex.EncodeToString(mac.Sum(nil))
	return out
}

// EnsureGroup идемпотентно создаёт consumer group для ready-stream.
// Группа может быть создана как scheduler'ом (раньше billing), так и billing.
func (b *Bus) EnsureGroup(ctx context.Context) error {
	err := b.client.XGroupCreateMkStream(ctx, b.stream, b.group, "0").Err()
	if err == nil {
		return nil
	}
	if strings.Contains(err.Error(), "BUSYGROUP") {
		return nil
	}
	return err
}

// backlogFromGroup считает реальный необработанный backlog consumer group:
// lag (не доставлено) + pending (доставлено, но не ack).
// Если Redis не смог посчитать lag (<0), используем оценку по entries_read,
// чтобы не возвращаться к XLEN всей истории stream'а.
func backlogFromGroup(group *redis.XInfoGroup, xlen int64) int64 {
	if group == nil {
		return 0
	}
	pending := group.Pending
	if pending < 0 {
		pending = 0
	}
	if group.Lag >= 0 {
		return pending + group.Lag
	}
	undelivered := xlen - group.EntriesRead
	if undelivered < 0 {
		undelivered = 0
	}
	return pending + undelivered
}

func (b *Bus) PendingBacklog(ctx context.Context) (int64, error) {
	groups, err := b.client.XInfoGroups(ctx, b.stream).Result()
	if err != nil {
		if strings.Contains(err.Error(), "NOGROUP") || strings.Contains(err.Error(), "no such key") {
			if ensureErr := b.EnsureGroup(ctx); ensureErr != nil {
				return 0, ensureErr
			}
			groups, err = b.client.XInfoGroups(ctx, b.stream).Result()
		}
		if err != nil {
			return 0, err
		}
	}
	for i := range groups {
		if groups[i].Name == b.group {
			group := groups[i]
			backlog := backlogFromGroup(&group, 0)
			if group.Lag < 0 {
				xlen, xerr := b.client.XLen(ctx, b.stream).Result()
				if xerr != nil {
					return 0, xerr
				}
				backlog = backlogFromGroup(&group, xlen)
			}
			return backlog, nil
		}
	}
	if err := b.EnsureGroup(ctx); err != nil {
		return 0, err
	}
	return 0, nil
}

func (b *Bus) PublishReady(ctx context.Context, fields map[string]string) error {
	signed := SignFields(b.signingKey, fields, time.Now().UTC())
	// Очистка потока выполняется безопасным retention по ack/last-delivered-id;
	// приблизительный MAXLEN при XADD мог бы удалить ещё не прочитанные задачи.
	args := &redis.XAddArgs{
		Stream: b.stream,
		Values: signed,
	}
	return b.client.XAdd(ctx, args).Err()
}

func (b *Bus) PublishDLQ(ctx context.Context, fields map[string]string) error {
	args := &redis.XAddArgs{
		Stream: b.dlqStream,
		MaxLen: 1000,
		Approx: true,
		Values: fields,
	}
	return b.client.XAdd(ctx, args).Err()
}

func (b *Bus) PushHeartbeat(ctx context.Context, ttl time.Duration, extra map[string]any) error {
	key := "scheduler:metrics:" + b.instanceID
	startedAt, rssMB, cpuPct := b.sampler.sample()
	fields := map[string]any{
		"instance_id":  b.instanceID,
		"service":      "scheduler",
		"started_at":   strconv.FormatInt(startedAt, 10),
		"last_seen_at": strconv.FormatInt(time.Now().UTC().Unix(), 10),
		"rss_mb":       fmtFloat(rssMB),
		"cpu_percent":  fmtFloat(cpuPct),
	}
	for k, v := range extra {
		fields[k] = v
	}
	pipe := b.client.Pipeline()
	pipe.HSet(ctx, key, fields)
	pipe.Expire(ctx, key, ttl)
	_, err := pipe.Exec(ctx)
	return err
}
