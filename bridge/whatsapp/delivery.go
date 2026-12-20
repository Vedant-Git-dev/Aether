package main

import (
	"context"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type presenceClient interface {
	SendChatPresence(context.Context, types.JID, types.ChatPresence, types.ChatPresenceMedia) error
}

type deliveryRequest struct {
	Kind, Account, Chat, Operation string
	ChatType                       string `json:"chat_type"`
	Active                         bool
}

type evidence struct {
	sync.Mutex
	changed bool
	entries map[[2]string]string
}

func (s *stream) recordReceipt(r *events.Receipt) {
	b := s.filter
	chat := r.Chat.ToNonAD().String()
	if r.IsFromMe || r.IsGroup || r.Sender.ToNonAD() != r.Chat.ToNonAD() || !b.allows(b.current, b.account, "direct", chat) || chat == b.scope.Owner {
		return
	}
	state := "delivered"
	if r.Type == types.ReceiptTypeRead {
		state = "read"
	} else if r.Type != types.ReceiptTypeDelivered {
		return
	}
	e := &s.receipts
	e.Lock()
	defer e.Unlock()
	for _, id := range r.MessageIDs {
		if !ownerID.MatchString(id) {
			continue
		}
		key := [2]string{chat, id}
		if e.entries[key] == "read" || e.entries[key] == state {
			continue
		}
		if e.entries == nil {
			e.entries = make(map[[2]string]string)
		}
		if len(e.entries) >= 256 {
			for k := range e.entries {
				delete(e.entries, k)
				break
			}
		}
		e.entries[key] = state
		e.changed = true
	}
}

func (e *evidence) takeChange() bool {
	e.Lock()
	defer e.Unlock()
	changed := e.changed
	e.changed = false
	return changed
}

func (b *bridge) delivery(f frame, client presenceClient) error {
	var q deliveryRequest
	if b.stream == nil || f.ID <= b.current.ID || decode(f.Payload, &q) != nil || !ownerID.MatchString(q.Operation) ||
		!b.allows(f.header, q.Account, q.ChatType, q.Chat) || q.Chat == b.scope.Owner {
		return invalid
	}
	jid, err := types.ParseJID(q.Chat)
	if err != nil {
		return invalid
	}
	b.current = f.header
	var id any
	outcome := "ambiguous"
	switch q.Kind {
	case "typing":
		ctx, cancel := context.WithTimeout(b.stream.ctx, time.Second)
		defer cancel()
		state := types.ChatPresencePaused
		if q.Active {
			state = types.ChatPresenceComposing
		}
		if client.SendChatPresence(ctx, jid, state, types.ChatPresenceMediaText) == nil {
			outcome = "accepted"
		}
	case "reconcile":
		e := &b.stream.receipts
		e.Lock()
		if state := e.entries[[2]string{q.Chat, q.Operation}]; state != "" {
			outcome, id = state, q.Operation
		}
		e.Unlock()
	default:
		return invalid
	}
	return b.write(map[string]any{"kind": "receipt", "operation": q.Operation, "message_id": id, "outcome": outcome})
}
