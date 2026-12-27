package main

import (
	"context"
	"encoding/base64"
	"net/http"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
)

func (s *session) execute(ctx context.Context, path string, r request) (any, error) {
	h := s.history
	if path == "/chats" {
		chats, err := h.chats()
		return result{"chats": chats}, err
	}
	if err := h.allowed(r.Chat); err != nil {
		return nil, err
	}
	chat, err := types.ParseJID(r.Chat)
	if err != nil {
		return nil, errInvalid
	}
	switch path {
	case "/history":
		if r.Before < 0 || r.Limit < 1 || r.Limit > 100 {
			return nil, errInvalid
		}
		messages, next, err := h.page(r.Chat, r.Before, r.Limit)
		return result{"messages": messages, "next": next}, err
	case "/baseline":
		position, err := h.baseline(r.Chat)
		return result{"position": position}, err
	case "/changes":
		if r.After < 0 {
			return nil, errInvalid
		}
		messages, position, err := h.changes(r.Chat, r.After)
		return result{"messages": messages, "position": position}, err
	case "/status":
		unread, marked, err := h.status(r.Chat)
		return result{"unread_count": unread, "is_marked_as_unread": marked}, err
	case "/unread":
		if r.Marked == nil {
			return nil, errInvalid
		}
		return result{}, s.mark(ctx, chat, *r.Marked)
	case "/send":
		msg, err := s.compose(ctx, r)
		if err != nil {
			return nil, err
		}
		return s.send(ctx, chat, msg)
	}
	original, err := h.get(r.Chat, r.ID)
	if err != nil {
		return nil, err
	}
	switch path {
	case "/get":
		return original, nil
	case "/read":
		return result{}, s.read(ctx, chat, original)
	case "/react":
		sender, err := types.ParseJID(original.Sender)
		if err != nil || r.Emoji == "" {
			return nil, errInvalid
		}
		reaction := s.client.BuildReaction(chat, sender, original.ID, r.Emoji)
		_, err = s.client.SendMessage(ctx, chat, reaction)
		return result{}, err
	case "/forward":
		if err := h.allowed(r.Destination); err != nil {
			return nil, err
		}
		destination, err := types.ParseJID(r.Destination)
		if err != nil {
			return nil, errInvalid
		}
		return s.send(ctx, destination, forward(original))
	case "/download":
		return s.download(ctx, original, r.Offset, r.Limit)
	}
	return nil, errInvalid
}

func (s *session) compose(ctx context.Context, r request) (*waE2E.Message, error) {
	if r.FileBase64 != "" {
		if r.Filename == "" || r.ReplyTo != "" {
			return nil, errInvalid
		}
		data, err := base64.StdEncoding.DecodeString(r.FileBase64)
		if err != nil || len(data) == 0 {
			return nil, errInvalid
		}
		if len(data) > 1<<20 {
			return nil, errTooLarge
		}
		upload, err := s.client.Upload(ctx, data, whatsmeow.MediaDocument)
		if err != nil {
			return nil, err
		}
		return &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{
			URL: &upload.URL, DirectPath: &upload.DirectPath, MediaKey: upload.MediaKey,
			FileSHA256: upload.FileSHA256, FileEncSHA256: upload.FileEncSHA256,
			FileLength: &upload.FileLength, FileName: &r.Filename, Caption: &r.Text,
			Mimetype: new(http.DetectContentType(data)),
		}}, nil
	}
	if strings.TrimSpace(r.Text) == "" {
		return nil, errInvalid
	}
	if r.ReplyTo == "" {
		return &waE2E.Message{Conversation: &r.Text}, nil
	}
	original, err := s.history.get(r.Chat, r.ReplyTo)
	if err != nil {
		return nil, err
	}
	return &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
		Text: &r.Text, ContextInfo: &waE2E.ContextInfo{
			StanzaID: &original.ID, Participant: &original.Sender, QuotedMessage: original.Raw,
		},
	}}, nil
}

// get decodes a fresh copy of the cached payload without quotes or sender
// metadata. Keep WhatsApp media references, but never forward the old context.
func forward(original message) *waE2E.Message {
	info := &waE2E.ContextInfo{IsForwarded: new(true), ForwardingScore: new(uint32(1))}
	msg := original.Raw
	switch original.Kind {
	case "image":
		msg.ImageMessage.ContextInfo = info
	case "video":
		msg.VideoMessage.ContextInfo = info
	case "audio":
		msg.AudioMessage.ContextInfo = info
	case "document":
		msg.DocumentMessage.ContextInfo = info
	case "sticker":
		msg.StickerMessage.ContextInfo = info
	default:
		return &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: &original.Text, ContextInfo: info}}
	}
	return msg
}

func (s *session) send(ctx context.Context, chat types.JID, msg *waE2E.Message) (result, error) {
	sender := s.client.Store.GetJID().ToNonAD()
	sent, err := s.client.SendMessage(ctx, chat, msg)
	if err != nil {
		return nil, err
	}
	// An acknowledged send must not become retryable on a local cache failure.
	err = s.history.saveOutgoing(chat, sender, sent.ID, sent.Timestamp, msg)
	return result{"id": sent.ID, "partial": err != nil}, nil
}

func (s *session) mark(ctx context.Context, chat types.JID, marked bool) error {
	last, err := s.history.last(chat.String())
	if err != nil {
		return err
	}
	if !marked {
		// WhatsApp clears actual unread messages together with a manual badge.
		count, _, err := s.history.status(chat.String())
		if err != nil {
			return err
		}
		if count > 0 {
			return errConflict
		}
	}
	sender, err := types.ParseJID(last.Sender)
	if err != nil {
		return errInvalid
	}
	key := s.client.BuildMessageKey(chat, sender, last.ID)
	patch := appstate.BuildMarkChatAsRead(chat, !marked, time.Unix(last.Timestamp, 0), key)
	if err := s.client.SendAppState(ctx, patch); err != nil {
		return err
	}
	return s.history.setUnread(chat.String(), marked)
}

func (s *session) read(ctx context.Context, chat types.JID, through message) error {
	pending, err := s.history.unreadUntil(through.Chat, through.ID)
	if err != nil {
		return err
	}
	batches := make(map[types.JID][]types.MessageID)
	for _, m := range pending {
		sender, err := types.ParseJID(m.Sender)
		if err != nil {
			return errInvalid
		}
		batches[sender] = append(batches[sender], m.ID)
	}
	for sender, ids := range batches {
		if err := s.client.MarkRead(ctx, ids, time.Now(), chat, sender); err != nil {
			return err
		}
		// Record only acknowledged IDs. A concurrent import may add older unread
		// messages, and a receipt is separate from the manual chat badge.
		if err := s.history.receipts(through.Chat, ids); err != nil {
			return err
		}
	}
	return nil
}
