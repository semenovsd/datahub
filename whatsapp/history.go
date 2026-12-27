package main

import (
	"database/sql"
	"errors"
	"net/url"

	_ "github.com/mattn/go-sqlite3"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/proto"
)

type history struct {
	db *sql.DB
}

var errTooManyUnread = errors.New("more than 1000 unread WhatsApp messages")

// The cache is private to one linked device. Its cursors are local sequence
// numbers, independent of the opaque WhatsApp IDs and second-resolution dates.
func openHistory(path string) (*history, error) {
	uri := url.URL{Scheme: "file", Path: path, RawQuery: "_secure_delete=on&_busy_timeout=5000"}
	db, err := sql.Open("sqlite3", uri.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`
        CREATE TABLE IF NOT EXISTS chats (
            chat TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL,
            marked BOOLEAN NOT NULL DEFAULT 0, cleared_at INTEGER NOT NULL DEFAULT 0,
            read_at INTEGER NOT NULL DEFAULT 0,
            locked BOOLEAN NOT NULL DEFAULT 0, limited BOOLEAN NOT NULL DEFAULT 0,
            ephemeral BOOLEAN NOT NULL DEFAULT 0,
            visible AS (NOT (locked OR limited OR ephemeral))
        );
        CREATE TABLE IF NOT EXISTS messages (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            chat TEXT NOT NULL, id TEXT NOT NULL, ts INTEGER NOT NULL,
            sender TEXT NOT NULL, outgoing BOOLEAN NOT NULL, unread BOOLEAN NOT NULL,
            live BOOLEAN NOT NULL, body BLOB,
            UNIQUE(chat,id)
        );
        CREATE INDEX IF NOT EXISTS timeline ON messages(chat,ts,position) WHERE body IS NOT NULL;
        CREATE INDEX IF NOT EXISTS changes ON messages(chat,position) WHERE live=1 AND outgoing=0 AND body IS NOT NULL;
        CREATE INDEX IF NOT EXISTS unread ON messages(chat,ts,position) WHERE unread=1;
    `)
	if err != nil {
		db.Close()
		return nil, err
	}
	return &history{db}, nil
}

func (h *history) close() error { return h.db.Close() }

func (h *history) write(apply func(*sql.Tx) error) error {
	tx, err := h.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err = apply(tx); err != nil {
		return err
	}
	return tx.Commit()
}

func rememberChat(tx *sql.Tx, c chatInfo, marked bool) error {
	_, err := tx.Exec(`INSERT INTO chats(chat,kind,label,marked) VALUES(?,?,?,?)
        ON CONFLICT(chat) DO UPDATE SET label=excluded.label WHERE chats.label=''`,
		c.ID, c.Kind, c.Label, marked)
	return err
}

// Only change privacy settings included in this update. A disappearing chat
// can still produce plain-text events without an expiration on the message.
func chatPrivacy(tx *sql.Tx, chat string, locked, limited, temporary *bool) error {
	_, err := tx.Exec(`UPDATE chats SET locked=coalesce(?,locked), limited=coalesce(?,limited),
        ephemeral=coalesce(?,ephemeral) WHERE chat=?`, locked, limited, temporary, chat)
	if err != nil {
		return err
	}
	_, err = tx.Exec(`DELETE FROM messages WHERE chat=(
        SELECT chat FROM chats WHERE chat=? AND NOT visible)`, chat)
	return err
}

func insertMessage(tx *sql.Tx, m message, live bool) error {
	body, err := proto.Marshal(m.Raw)
	if err != nil {
		return err
	}
	_, err = tx.Exec(`INSERT INTO messages(chat,id,ts,sender,outgoing,unread,live,body)
        SELECT chat, ?, ?, ?, ?, (? AND ? > read_at), ?, ? FROM chats
        WHERE chat=? AND visible AND ? > cleared_at
        ON CONFLICT(chat,id) DO NOTHING`,
		m.ID, m.Timestamp, m.Sender, m.Outgoing, m.Unread, m.Timestamp, live, body, m.Chat, m.Timestamp)
	return err
}

// Retain the ID and position as a tombstone so a duplicate history batch cannot
// restore revoked content or break a cursor held by another reader.
func revoke(tx *sql.Tx, chat, id string) error {
	_, err := tx.Exec(`INSERT INTO messages(chat,id,ts,sender,outgoing,unread,live)
        VALUES(?,?,0,'',0,0,0)
        ON CONFLICT(chat,id) DO UPDATE SET body=NULL,unread=0`, chat, id)
	return err
}

func (h *history) clearChat(chat string, through int64) error {
	return h.write(func(tx *sql.Tx) error {
		_, err := tx.Exec(`UPDATE chats SET marked=0,cleared_at=max(cleared_at,?) WHERE chat=?`, through, chat)
		if err != nil {
			return err
		}
		_, err = tx.Exec(`UPDATE messages SET body=NULL,unread=0 WHERE chat=? AND ts<=? AND body IS NOT NULL`, chat, through)
		return err
	})
}

func (h *history) chats() ([]chatInfo, error) {
	rows, err := h.db.Query(`SELECT chat,kind,coalesce(nullif(label,''),chat)
        FROM chats WHERE visible ORDER BY kind='saved' DESC, label COLLATE NOCASE, chat`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	chats := []chatInfo{}
	for rows.Next() {
		var c chatInfo
		if err := rows.Scan(&c.ID, &c.Kind, &c.Label); err != nil {
			return nil, err
		}
		chats = append(chats, c)
	}
	return chats, rows.Err()
}

func (h *history) allowed(chat string) error {
	var id string
	return h.db.QueryRow("SELECT chat FROM chats WHERE chat=? AND visible", chat).Scan(&id)
}

const messageColumns = `SELECT chat,id,ts,sender,outgoing,unread,position,body FROM messages WHERE body IS NOT NULL AND chat=?`

func scanMessage(row interface{ Scan(...any) error }) (message, error) {
	var m message
	var body []byte
	if err := row.Scan(&m.Chat, &m.ID, &m.Timestamp, &m.Sender, &m.Outgoing, &m.Unread, &m.Position, &body); err != nil {
		return message{}, err
	}
	m.Raw = &waE2E.Message{}
	if err := proto.Unmarshal(body, m.Raw); err != nil {
		return message{}, err
	}
	m.describe()
	return m, nil
}

func (h *history) get(chat, id string) (message, error) {
	return scanMessage(h.db.QueryRow(messageColumns+" AND id=?", chat, id))
}

func (h *history) last(chat string) (message, error) {
	return scanMessage(h.db.QueryRow(messageColumns+" ORDER BY ts DESC,position DESC LIMIT 1", chat))
}

func (h *history) messages(query string, args ...any) ([]message, error) {
	rows, err := h.db.Query(messageColumns+query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	page := []message{}
	for rows.Next() {
		m, err := scanMessage(rows)
		if err != nil {
			return nil, err
		}
		page = append(page, m)
	}
	return page, rows.Err()
}

func (h *history) page(chat string, before int64, limit int) ([]message, int64, error) {
	const order = " ORDER BY ts DESC,position DESC LIMIT ?"
	var page []message
	var err error
	if before == 0 {
		page, err = h.messages(order, chat, limit+1)
	} else {
		page, err = h.messages(` AND (ts,position)<(SELECT ts,position FROM messages WHERE chat=? AND position=?)`+order,
			chat, chat, before, limit+1)
	}
	if err != nil || len(page) <= limit {
		return page, 0, err
	}
	return page[:limit], page[limit-1].Position, nil
}

func (h *history) baseline(chat string) (int64, error) {
	var pos int64
	err := h.db.QueryRow(`SELECT coalesce((SELECT max(position) FROM messages WHERE chat=? AND live=1 AND outgoing=0 AND body IS NOT NULL),0)
        FROM chats WHERE chat=? AND visible`, chat, chat).Scan(&pos)
	return pos, err
}

func (h *history) changes(chat string, after int64) ([]message, int64, error) {
	page, err := h.messages(" AND live=1 AND outgoing=0 AND position>? ORDER BY position LIMIT 100", chat, after)
	if len(page) > 0 {
		after = page[len(page)-1].Position
	}
	return page, after, err
}

func (h *history) status(chat string) (int, bool, error) {
	var count int
	var marked bool
	err := h.db.QueryRow(`SELECT (SELECT count(*) FROM messages WHERE chat=? AND unread=1),marked
        FROM chats WHERE chat=? AND visible`, chat, chat).Scan(&count, &marked)
	return count, marked, err
}

func (h *history) setUnread(chat string, marked bool) error {
	_, err := h.db.Exec("UPDATE chats SET marked=? WHERE chat=?", marked, chat)
	return err
}

const unreadRange = ` WHERE chat=? AND unread=1 AND (ts,position)<=(
    SELECT ts,position FROM messages WHERE chat=? AND id=?)`

// Only keys and senders are required for batching receipts. Bound the whole
// operation before the caller sends the first batch.
func (h *history) unreadUntil(chat, id string) ([]message, error) {
	rows, err := h.db.Query("SELECT id,sender,ts FROM messages"+unreadRange+" ORDER BY ts,position LIMIT 1001", chat, chat, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	pending := []message{}
	for rows.Next() {
		if len(pending) == 1000 {
			return nil, errTooManyUnread
		}
		m := message{Chat: chat, Unread: true}
		if err := rows.Scan(&m.ID, &m.Sender, &m.Timestamp); err != nil {
			return nil, err
		}
		pending = append(pending, m)
	}
	return pending, rows.Err()
}
