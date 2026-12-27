package main

import (
	"context"
	"errors"
	"log"
	"os"
	"path/filepath"
	"sync"
	"time"

	_ "github.com/mattn/go-sqlite3"
	qrcode "github.com/skip2/go-qrcode"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types/events"
)

// The key is a digest of a random per-source capability held by Data Hub.
// A session never changes accounts. Only a pending source can request a QR.
const dataDir = "/var/lib/datahub/whatsapp"

type pairing struct {
	Status   string `json:"status"`
	Identity string `json:"identity,omitempty"`
	Name     string `json:"name,omitempty"`
	PNG      []byte `json:"qr_png,omitempty"`
}

type session struct {
	client        *whatsmeow.Client
	devices       *sqlstore.Container
	history       *history
	cancel        context.CancelFunc
	stateMu       sync.Mutex
	state         pairing
	expires       time.Time
	handler       uint32
	historyFailed bool
	media         mediaBuffer
}

func openSession(dir string, allowPair bool) (*session, error) {
	if allowPair {
		if err := os.MkdirAll(dir, 0700); err != nil {
			return nil, err
		}
	} else if _, err := os.Stat(filepath.Join(dir, "device.db")); err != nil {
		return nil, errOffline
	}
	ctx, cancel := context.WithCancel(context.Background())
	store, err := sqlstore.New(ctx, "sqlite3", "file:"+filepath.Join(dir, "device.db")+"?_foreign_keys=on&_busy_timeout=5000&_journal_mode=WAL", nil)
	if err != nil {
		cancel()
		return nil, err
	}
	device, err := store.GetFirstDevice(ctx)
	historyPath := filepath.Join(dir, "history.db")
	if err == nil && device.ID == nil {
		// A logged-out device can leave a cache behind, including if the owner
		// never polled the final QR status. Never re-pair that directory.
		if _, statErr := os.Stat(historyPath); !allowPair || !errors.Is(statErr, os.ErrNotExist) {
			err = errOffline
		}
	}
	if err != nil {
		cancel()
		store.Close()
		return nil, err
	}
	cache, err := openHistory(historyPath)
	if err != nil {
		cancel()
		store.Close()
		return nil, err
	}

	client := whatsmeow.NewClient(device, nil)
	client.BackgroundEventCtx = ctx
	client.InitialAutoReconnect = device.ID != nil
	s := &session{client: client, history: cache, devices: store, cancel: cancel, state: pairing{Status: "waiting"}}
	s.handler = client.AddEventHandler(s.onEvent)
	if device.ID == nil {
		codes, err := client.GetQRChannel(ctx)
		if err != nil {
			s.close()
			return nil, err
		}
		go s.watchQR(ctx, codes)
	}
	if err := client.ConnectContext(ctx); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

func (s *session) watchQR(ctx context.Context, codes <-chan whatsmeow.QRChannelItem) {
	for {
		select {
		case <-ctx.Done():
			return
		case item, ok := <-codes:
			if !ok {
				return
			}
			s.updateQR(item)
		}
	}
}

func (s *session) updateQR(item whatsmeow.QRChannelItem) {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	if s.state.Status != "waiting" {
		return
	}
	s.state.PNG = nil
	switch item.Event {
	case whatsmeow.QRChannelEventCode:
		png, err := qrcode.Encode(item.Code, qrcode.Medium, 384)
		if err == nil {
			s.state.PNG = png
			s.expires = time.Now().Add(item.Timeout)
			return
		}
	case "success":
		// Wait for the post-pairing connection before exposing the account.
		return
	}
	s.state.Status = "expired"
}

func (s *session) onEvent(event any) {
	switch event.(type) {
	case *events.Connected:
		id := s.client.Store.GetJID().ToNonAD()
		s.stateMu.Lock()
		s.state = pairing{Status: "ready", Identity: id.String(), Name: "WhatsApp +" + id.User}
		s.stateMu.Unlock()
	case *events.LoggedOut:
		s.stateMu.Lock()
		s.state = pairing{Status: "logged_out"}
		s.stateMu.Unlock()
		return
	}
	if err := s.history.handle(s.client, event); err != nil {
		log.Printf("history update failed for %T (%T)", event, err)
		s.stateMu.Lock()
		s.historyFailed = true
		s.stateMu.Unlock()
	}
}

func (s *session) pairing() pairing {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	result := s.state
	if time.Now().After(s.expires) {
		result.PNG = nil
	}
	return result
}

func (s *session) available() bool {
	if !s.client.WaitForConnection(5 * time.Second) {
		return false
	}
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	return s.state.Status == "ready" && !s.historyFailed
}

func (s *session) close() error {
	s.cancel()
	s.media.clear()
	s.client.Disconnect()
	s.client.RemoveEventHandler(s.handler)
	return errors.Join(s.history.close(), s.devices.Close())
}

// Hub permissions have already been revoked. Always erase local data even
// when the phone must finish unlinking the device.
func (s *session) unlink(ctx context.Context, dir string) (bool, error) {
	unlinked := false
	if s != nil {
		unlinked = s.client.Store.GetJID().IsEmpty() || (s.client.WaitForConnection(5*time.Second) && s.client.Logout(ctx) == nil)
		if err := s.close(); err != nil {
			log.Printf("session close failed (%T)", err)
		}
	}
	return unlinked, os.RemoveAll(dir)
}
