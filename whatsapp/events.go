package main

import (
	"cmp"
	"context"
	"database/sql"
	"slices"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

// Always use the phone-number JID as the private chat policy key. An unmapped
// LID must not become a second chat that bypasses a phone-number exclusion.
// Never issue network lookups from the event handler.
func historyJID(client *whatsmeow.Client, jid types.JID) types.JID {
	jid = jid.ToNonAD()
	if jid.Server == types.HiddenUserServer {
		if jid == client.Store.GetLID().ToNonAD() {
			return client.Store.GetJID().ToNonAD()
		}
		if pn, err := client.Store.GetAltJID(context.Background(), jid); err == nil && !pn.IsEmpty() {
			return pn.ToNonAD()
		}
	}
	return jid
}

func identifyChat(jid, own types.JID) chatInfo {
	if jid.User == "" {
		return chatInfo{}
	}
	switch {
	case jid == own.ToNonAD():
		return chatInfo{ID: jid.String(), Kind: "saved", Label: "Saved Messages"}
	case jid.Server == types.GroupServer:
		return chatInfo{ID: jid.String(), Kind: "group"}
	case jid.Server == types.DefaultUserServer:
		return chatInfo{ID: jid.String(), Kind: "private"}
	default:
		return chatInfo{}
	}
}

func eventChat(client *whatsmeow.Client, jid types.JID, name string) chatInfo {
	c := identifyChat(jid, client.Store.GetJID())
	switch c.Kind {
	case "private":
		contact, _ := client.Store.Contacts.GetContact(context.Background(), jid)
		c.Label = cmp.Or(contact.FullName, contact.FirstName, contact.BusinessName, contact.PushName, name)
	case "group":
		c.Label = name
	}
	return c
}

func (h *history) handle(client *whatsmeow.Client, event any) error {
	chatID := func(jid types.JID) string { return historyJID(client, jid).String() }
	switch evt := event.(type) {
	case *events.Connected:
		own := client.Store.GetJID().ToNonAD()
		return h.write(func(tx *sql.Tx) error { return rememberChat(tx, identifyChat(own, own), false) })
	case *events.HistorySync:
		for _, conv := range evt.Data.GetConversations() {
			if err := h.importChat(client, conv); err != nil {
				return err
			}
		}
	case *events.Message:
		jid := historyJID(client, evt.Info.Chat)
		var name string
		if !evt.Info.IsFromMe && !evt.Info.IsGroup {
			name = evt.Info.PushName
		}
		c := eventChat(client, jid, name)
		if c.ID == "" {
			return nil
		}
		return h.write(func(tx *sql.Tx) error {
			if err := rememberChat(tx, c, false); err != nil {
				return err
			}
			live := evt.SourceWebMsg == nil || evt.UnavailableRequestID != ""
			return recordEvent(tx, c.ID, evt, live, !evt.Info.IsFromMe)
		})
	case *events.DeleteForMe:
		chat := chatID(evt.ChatJID)
		return h.write(func(tx *sql.Tx) error { return revoke(tx, chat, evt.MessageID) })
	case *events.ClearChat:
		return h.clearChat(chatID(evt.JID), cmp.Or(evt.Action.GetMessageRange().GetLastMessageTimestamp(), evt.Timestamp.Unix()))
	case *events.DeleteChat:
		return h.clearChat(chatID(evt.JID), cmp.Or(evt.Action.GetMessageRange().GetLastMessageTimestamp(), evt.Timestamp.Unix()))
	case *events.MarkChatAsRead:
		if evt.Action != nil {
			return h.markFromDevice(chatID(evt.JID), evt)
		}
	case *events.Receipt:
		if evt.Type == types.ReceiptTypeReadSelf || evt.Type == types.ReceiptTypeRead && evt.IsFromMe {
			return h.receipts(chatID(evt.Chat), evt.MessageIDs)
		}
	case *events.Contact:
		_, err := h.db.Exec("UPDATE chats SET label=? WHERE chat=? AND kind='private'", evt.Action.GetFullName(), chatID(evt.JID))
		return err
	case *events.GroupInfo:
		if evt.Ephemeral != nil {
			err := h.write(func(tx *sql.Tx) error {
				return chatPrivacy(tx, chatID(evt.JID), nil, nil, &evt.Ephemeral.IsEphemeral)
			})
			if err != nil {
				return err
			}
		}
		if evt.Name != nil {
			_, err := h.db.Exec("UPDATE chats SET label=? WHERE chat=? AND kind='group'", evt.Name.Name, chatID(evt.JID))
			return err
		}
	}
	return nil
}

func (h *history) importChat(client *whatsmeow.Client, conv *waHistorySync.Conversation) error {
	jid, err := types.ParseJID(conv.GetID())
	if err != nil {
		return nil
	}
	jid = historyJID(client, jid)
	c := eventChat(client, jid, cmp.Or(conv.GetDisplayName(), conv.GetName()))
	if c.ID == "" {
		return nil
	}
	var temporary *bool
	if conv.EphemeralExpiration != nil || conv.AfterReadDuration != nil {
		temporary = new(conv.GetEphemeralExpiration() != 0 || conv.GetAfterReadDuration() != 0)
	}
	return h.write(func(tx *sql.Tx) error {
		if err := rememberChat(tx, c, conv.GetMarkedAsUnread()); err != nil {
			return err
		}
		if conv.Locked != nil || conv.LimitSharing != nil || temporary != nil {
			if err := chatPrivacy(tx, c.ID, conv.Locked, conv.LimitSharing, temporary); err != nil {
				return err
			}
		}
		if conv.GetLocked() || conv.GetLimitSharing() || temporary != nil && *temporary {
			return nil
		}
		batch, firstUnread := orderedBatch(conv)
		for i, item := range batch {
			web := item.GetMessage()
			if web.GetKey().GetID() == "" {
				continue
			}
			switch web.GetMessageStubType() {
			case waWeb.WebMessageInfo_REVOKE, waWeb.WebMessageInfo_ADMIN_REVOKE:
				if err := revoke(tx, c.ID, web.GetKey().GetID()); err != nil {
					return err
				}
				continue
			}
			evt, err := client.ParseWebMessage(jid, web)
			if err != nil {
				continue
			}
			if err = recordEvent(tx, c.ID, evt, false, i >= firstUnread && !evt.Info.IsFromMe); err != nil {
				return err
			}
		}
		return nil
	})
}

func orderedBatch(conv *waHistorySync.Conversation) ([]*waHistorySync.HistorySyncMsg, int) {
	// Sync batches can arrive newest-first. Insert oldest-first for stable
	// positions, assigning unread state only to the latest incoming messages.
	batch := slices.Clone(conv.GetMessages())
	slices.SortStableFunc(batch, func(a, b *waHistorySync.HistorySyncMsg) int {
		return cmp.Or(cmp.Compare(a.GetMessage().GetMessageTimestamp(), b.GetMessage().GetMessageTimestamp()),
			cmp.Compare(a.GetMsgOrderID(), b.GetMsgOrderID()))
	})
	firstUnread := len(batch)
	for count := conv.GetUnreadCount(); count > 0 && firstUnread > 0; {
		firstUnread--
		web := batch[firstUnread].GetMessage()
		if !web.GetKey().GetFromMe() && web.GetMessage() != nil && web.GetMessage().GetProtocolMessage() == nil {
			count--
		}
	}
	return batch, firstUnread
}

func recordEvent(tx *sql.Tx, chat string, evt *events.Message, live, unread bool) error {
	info := evt.Info
	if info.ID == "" || info.Sender.IsEmpty() {
		return nil
	}
	sender := info.Sender.ToNonAD().String()
	if !info.IsGroup && !info.IsFromMe {
		sender = chat
	}
	if p := evt.Message.GetProtocolMessage(); p != nil {
		if live {
			switch p.GetType() {
			case waE2E.ProtocolMessage_EPHEMERAL_SETTING:
				temporary := p.GetEphemeralExpiration() != 0
				return chatPrivacy(tx, chat, nil, nil, &temporary)
			case waE2E.ProtocolMessage_LIMIT_SHARING:
				limited := p.GetLimitSharing().GetSharingLimited()
				return chatPrivacy(tx, chat, nil, &limited, nil)
			}
		}
		target := p.GetKey().GetID()
		if target == "" {
			return nil
		}
		switch p.GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			return revoke(tx, chat, target)
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			edit := *evt
			edit.Message = p.GetEditedMessage()
			raw := cacheContent(&edit)
			if raw == nil {
				return nil
			}
			body, err := proto.Marshal(raw)
			if err != nil {
				return err
			}
			_, err = tx.Exec(`UPDATE messages SET body=? WHERE chat=? AND id=? AND sender=? AND body IS NOT NULL`,
				body, chat, target, sender)
			return err
		}
		return nil
	}
	raw := cacheContent(evt)
	if raw == nil {
		return nil
	}
	return insertMessage(tx, message{
		Chat: chat, ID: info.ID, Sender: sender, Timestamp: info.Timestamp.Unix(),
		Outgoing: info.IsFromMe, Unread: unread, Raw: raw,
	}, live)
}

func (h *history) saveOutgoing(chat, sender types.JID, id string, timestamp time.Time, msg *waE2E.Message) error {
	c := identifyChat(chat.ToNonAD(), sender)
	if c.ID == "" {
		return nil
	}
	raw := cacheContent(&events.Message{Message: msg})
	if raw == nil {
		return nil
	}
	return h.write(func(tx *sql.Tx) error {
		if err := rememberChat(tx, c, false); err != nil {
			return err
		}
		return insertMessage(tx, message{
			Chat: c.ID, ID: id, Sender: sender.ToNonAD().String(), Timestamp: timestamp.Unix(), Outgoing: true, Raw: raw,
		}, false)
	})
}

func (h *history) receipts(chat string, ids []string) error {
	return h.write(func(tx *sql.Tx) error {
		for _, id := range ids {
			_, err := tx.Exec("UPDATE messages SET unread=0 WHERE chat=? AND id=? AND unread=1", chat, id)
			if err != nil {
				return err
			}
		}
		return nil
	})
}

func (h *history) markFromDevice(chat string, evt *events.MarkChatAsRead) error {
	if !evt.Action.GetRead() {
		return h.setUnread(chat, true)
	}
	through := cmp.Or(evt.Action.GetMessageRange().GetLastMessageTimestamp(), evt.Timestamp.Unix())
	return h.write(func(tx *sql.Tx) error {
		_, err := tx.Exec("UPDATE chats SET marked=0,read_at=max(read_at,?) WHERE chat=?", through, chat)
		if err != nil {
			return err
		}
		_, err = tx.Exec("UPDATE messages SET unread=0 WHERE chat=? AND ts<=? AND unread=1", chat, through)
		return err
	})
}
