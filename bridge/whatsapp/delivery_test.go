package main

import (
	"bytes"
	"context"
	"encoding/json"
	"testing"

	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type typingLog struct {
	chat   types.JID
	states []types.ChatPresence
}

func (l *typingLog) SendChatPresence(_ context.Context, chat types.JID, state types.ChatPresence, _ types.ChatPresenceMedia) error {
	l.chat = chat
	l.states = append(l.states, state)
	return nil
}
func TestTypingAndReceipts(t *testing.T) {
	s := sampleStream()
	b := s.filter
	b.stream = s
	l := &typingLog{}
	q := deliveryRequest{Kind: "typing", Account: b.account, ChatType: "direct", Chat: b.scope.Direct[0], Active: true, Operation: "3EB0012345678901234567"}
	run := func() error {
		raw, _ := json.Marshal(q)
		h := b.current
		h.ID++
		return b.delivery(frame{h, raw}, l)
	}
	if run() != nil || l.chat.String() != q.Chat || l.states[0] != types.ChatPresenceComposing {
		t.Fatal("wrong typing destination")
	}
	q.Active = false
	if run() != nil || l.states[1] != types.ChatPresencePaused {
		t.Fatal("typing did not stop")
	}
	q.Chat = "12025550102@s.whatsapp.net"
	if run() == nil || len(l.states) != 2 {
		t.Fatal("unlisted destination")
	}
	q.Chat = b.scope.Direct[0]
	q.Kind = "reconcile"
	r := &events.Receipt{MessageSource: types.MessageSource{Chat: l.chat, Sender: l.chat, IsFromMe: true}, Type: types.ReceiptTypeRead, MessageIDs: []string{q.Operation}}
	s.receive(r)
	if s.receipts.takeChange() || run() != nil || !bytes.Contains(b.out.(*bytes.Buffer).Bytes(), []byte("ambiguous")) {
		t.Fatal("self receipt accepted")
	}
	r.IsFromMe = false
	s.receive(r)
	r.Type = types.ReceiptTypeDelivered
	s.receive(r)
	if !s.receipts.takeChange() || run() != nil || !bytes.Contains(b.out.(*bytes.Buffer).Bytes(), []byte(`"outcome":"read"`)) {
		t.Fatal("lost read evidence")
	}
}
