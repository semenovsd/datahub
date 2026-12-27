package main

import (
	"context"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/proto"
)

// One in-memory object per device for consecutive MCP pages. A new request
// must still resolve the current message and permissions before every page.
type mediaBuffer struct {
	mu     sync.Mutex
	raw    *waE2E.Message
	data   []byte
	expiry *time.Timer
}

func (b *mediaBuffer) clear() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.data, b.raw = nil, nil
	if b.expiry != nil {
		b.expiry.Stop()
	}
}

func (s *session) download(ctx context.Context, m message, offset, limit int) ([]byte, error) {
	if m.File == nil || offset < 0 || limit < 0 {
		return nil, errInvalid
	}
	if m.File.Size == 0 || m.File.Size > 40<<20 {
		return nil, errTooLarge
	}
	if uint64(offset) >= m.File.Size {
		return []byte{}, nil
	}

	b := &s.media
	b.mu.Lock()
	defer b.mu.Unlock()
	data := b.data
	if !proto.Equal(b.raw, m.Raw) {
		var err error
		data, err = s.client.DownloadAny(ctx, m.Raw)
		if err != nil {
			return nil, err
		}
		if uint64(len(data)) != m.File.Size {
			return nil, errInvalid
		}
	}
	if limit == 0 {
		return data[offset:], nil
	}
	if b.expiry != nil {
		b.expiry.Stop()
	}
	b.raw, b.data = m.Raw, data
	b.expiry = time.AfterFunc(2*time.Minute, b.clear)
	return data[offset:][:min(limit, len(data)-offset)], nil
}
