package main

import (
	"cmp"
	"mime"
	"strings"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

type chatInfo struct {
	ID    string `json:"id"`
	Label string `json:"label"`
	Kind  string `json:"kind"`
}

type fileInfo struct {
	Filename    string `json:"filename"`
	ContentType string `json:"content_type"`
	Size        uint64 `json:"size"`
}

type message struct {
	Chat      string         `json:"chat"`
	ID        string         `json:"id"`
	Sender    string         `json:"sender"`
	Timestamp int64          `json:"timestamp"`
	Outgoing  bool           `json:"outgoing"`
	Unread    bool           `json:"unread"`
	Position  int64          `json:"position"`
	Text      string         `json:"text"`
	Kind      string         `json:"kind"`
	File      *fileInfo      `json:"file,omitempty"`
	Raw       *waE2E.Message `json:"-"`
}

// Never retain temporary content, quoted messages, previews or control payloads.
// Copy media before removing its context: the event belongs to whatsmeow.
func cacheContent(evt *events.Message) *waE2E.Message {
	web := evt.SourceWebMsg
	if evt.IsEphemeral || evt.IsViewOnce || web.GetEphemeralDuration() > 0 || web.GetEphemeralExpirationTimestamp() > 0 {
		return nil
	}
	msg := evt.Message
	ctx := msg.GetMessageContextInfo()
	if ctx.GetLimitSharing().GetSharingLimited() || ctx.GetLimitSharingV2().GetSharingLimited() {
		return nil
	}
	switch {
	case msg.GetConversation() != "":
		return &waE2E.Message{Conversation: msg.Conversation}
	case msg.GetExtendedTextMessage() != nil:
		v := msg.ExtendedTextMessage
		if !v.GetViewOnce() && permanent(v.ContextInfo) && v.GetText() != "" {
			return &waE2E.Message{Conversation: v.Text}
		}
	case msg.GetImageMessage() != nil:
		v := msg.ImageMessage
		if !v.GetViewOnce() && permanent(v.ContextInfo) {
			m := proto.CloneOf(v)
			m.ContextInfo, m.JPEGThumbnail = nil, nil
			return &waE2E.Message{ImageMessage: m}
		}
	case msg.GetVideoMessage() != nil:
		v := msg.VideoMessage
		if !v.GetViewOnce() && permanent(v.ContextInfo) {
			m := proto.CloneOf(v)
			m.ContextInfo, m.JPEGThumbnail = nil, nil
			return &waE2E.Message{VideoMessage: m}
		}
	case msg.GetAudioMessage() != nil:
		v := msg.AudioMessage
		if !v.GetViewOnce() && permanent(v.ContextInfo) {
			m := proto.CloneOf(v)
			m.ContextInfo = nil
			return &waE2E.Message{AudioMessage: m}
		}
	case msg.GetDocumentMessage() != nil:
		v := msg.DocumentMessage
		if permanent(v.ContextInfo) {
			m := proto.CloneOf(v)
			m.ContextInfo, m.JPEGThumbnail = nil, nil
			return &waE2E.Message{DocumentMessage: m}
		}
	case msg.GetStickerMessage() != nil:
		v := msg.StickerMessage
		if permanent(v.ContextInfo) {
			m := proto.CloneOf(v)
			m.ContextInfo = nil
			return &waE2E.Message{StickerMessage: m}
		}
	}
	return nil
}

func permanent(ctx *waE2E.ContextInfo) bool {
	return ctx.GetExpiration() == 0 && ctx.GetAfterReadDuration() == 0
}

type mediaFile interface {
	GetMimetype() string
	GetFileLength() uint64
}

func attachment(file mediaFile, name, fallback string) *fileInfo {
	contentType, _, _ := mime.ParseMediaType(file.GetMimetype())
	parts := strings.FieldsFunc(name, func(r rune) bool { return r == '/' || r == '\\' })
	if len(parts) > 0 {
		name = strings.Map(func(r rune) rune {
			if r < ' ' || r == 127 {
				return -1
			}
			return r
		}, parts[len(parts)-1])
	} else {
		name = ""
	}
	if name == "" || name == "." || name == ".." {
		name = fallback
	}
	return &fileInfo{name, cmp.Or(contentType, "application/octet-stream"), file.GetFileLength()}
}

func (m *message) describe() {
	raw := m.Raw
	switch {
	case raw.ImageMessage != nil:
		v := raw.ImageMessage
		m.Kind, m.Text, m.File = "image", v.GetCaption(), attachment(v, "", "image.jpg")
	case raw.VideoMessage != nil:
		v := raw.VideoMessage
		m.Kind, m.Text, m.File = "video", v.GetCaption(), attachment(v, "", "video.mp4")
	case raw.AudioMessage != nil:
		v := raw.AudioMessage
		m.Kind, m.Text, m.File = "audio", v.GetCaption(), attachment(v, "", "audio.ogg")
	case raw.DocumentMessage != nil:
		v := raw.DocumentMessage
		m.Kind, m.Text, m.File = "document", v.GetCaption(), attachment(v, v.GetFileName(), "document")
	case raw.StickerMessage != nil:
		m.Kind, m.File = "sticker", attachment(raw.StickerMessage, "", "sticker.webp")
	default:
		m.Kind, m.Text = "text", raw.GetConversation()
	}
}
