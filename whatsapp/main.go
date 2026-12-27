// The linked device is owned by this process. Data Hub handles user access,
// command receipts and observation. The socket is shared only with its workers.
package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

const socketPath = "/run/datahub-wa/service.sock"

var (
	cleanupKey  = regexp.MustCompile(`^[a-f0-9]{64}$`)
	capability  = regexp.MustCompile(`^[a-zA-Z0-9_-]{54}$`)
	errOffline  = errors.New("device offline")
	errInvalid  = errors.New("invalid operation")
	errTooLarge = errors.New("file too large")
	errConflict = errors.New("unread messages remain")
)

type request struct {
	Chat        string `json:"chat"`
	ID          string `json:"id"`
	Text        string `json:"text"`
	Filename    string `json:"filename"`
	FileBase64  string `json:"file_base64"`
	ReplyTo     string `json:"reply_to"`
	Destination string `json:"destination"`
	Emoji       string `json:"emoji"`
	Before      int64  `json:"before"`
	Limit       int    `json:"limit"`
	Offset      int    `json:"offset"`
	After       int64  `json:"after"`
	Marked      *bool  `json:"marked"`
}

type result map[string]any

type service struct {
	devices sync.Map // directory -> *account
}

type account struct {
	mu      sync.Mutex
	session *session
	revoked bool
}

func (srv *service) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok || !capability.MatchString(token) && !(r.URL.Path == "/disconnect" && cleanupKey.MatchString(token)) {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	var req request
	if r.Method != http.MethodPost || json.NewDecoder(http.MaxBytesReader(w, r.Body, 2<<20)).Decode(&req) != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	// Revocation keeps only a deletion key. It cannot authorize a read or
	// recreate the session even while the device service is unreachable.
	key := token
	if capability.MatchString(token) {
		digest := sha256.Sum256([]byte(token))
		key = hex.EncodeToString(digest[:])
	}
	dir := filepath.Join(dataDir, key)
	ctx, cancel := context.WithTimeout(r.Context(), 25*time.Second)
	defer cancel()
	value, _ := srv.devices.LoadOrStore(dir, &account{})
	device := value.(*account)
	data, err := device.run(ctx, dir, r.URL.Path, req)
	if r.URL.Path == "/disconnect" {
		srv.devices.CompareAndDelete(dir, device)
	}
	if err != nil {
		w.WriteHeader(errorStatus(err))
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if file, ok := data.([]byte); ok {
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Write(file)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(data)
}

func errorStatus(err error) int {
	switch {
	case errors.Is(err, sql.ErrNoRows):
		return http.StatusNotFound
	case errors.Is(err, errInvalid):
		return http.StatusBadRequest
	case errors.Is(err, errConflict), errors.Is(err, errTooManyUnread):
		return http.StatusConflict
	case errors.Is(err, errTooLarge):
		return http.StatusRequestEntityTooLarge
	case errors.Is(err, errOffline):
		return http.StatusServiceUnavailable
	default:
		log.Printf("device operation failed (%T)", err)
		return http.StatusBadGateway
	}
}

func (a *account) run(ctx context.Context, dir, path string, req request) (any, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.revoked {
		return nil, errOffline
	}
	if err := ctx.Err(); err != nil && path != "/disconnect" {
		return nil, err
	}
	if a.session == nil {
		s, err := openSession(dir, path == "/pair")
		if err == errOffline && path == "/pair" {
			return pairing{Status: "expired"}, nil
		}
		if err != nil && path != "/disconnect" {
			return nil, err
		}
		a.session = s
	}
	switch path {
	case "/disconnect":
		a.revoked = true
		unlinked, err := a.session.unlink(ctx, dir)
		a.session = nil
		return result{"unlinked": unlinked}, err
	case "/pair":
		return a.session.pairing(), nil
	}
	if !a.session.available() {
		return nil, errOffline
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return a.session.execute(ctx, path, req)
}

func (srv *service) close() {
	srv.devices.Range(func(_, value any) bool {
		a := value.(*account)
		a.mu.Lock()
		defer a.mu.Unlock()
		if a.session != nil {
			a.session.close()
		}
		return true
	})
}

func main() {
	syscall.Umask(0077)
	if info, err := os.Lstat(socketPath); err == nil && info.Mode()&os.ModeSocket != 0 {
		if err := os.Remove(socketPath); err != nil {
			log.Fatal(err)
		}
	}
	listener, err := net.Listen("unix", socketPath)
	if err != nil {
		log.Fatal(err)
	}
	srv := &service{}
	server := &http.Server{Handler: srv, ReadTimeout: 10 * time.Second, WriteTimeout: 35 * time.Second, IdleTimeout: 30 * time.Second}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	go func() {
		if err := server.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
			log.Fatal(err)
		}
	}()
	<-ctx.Done()
	server.Shutdown(context.Background())
	srv.close()
}
