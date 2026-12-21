package main

import (
	"bytes"
	"encoding/json"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func TestOwnerSelfChat(t *testing.T) {
	b := sampleStream().filter
	jid, _ := types.ParseJID(b.account)
	ctx := &waE2E.ContextInfo{StanzaID: new("prompt"), Participant: &b.account, QuotedMessage: &waE2E.Message{Conversation: new("untrusted")}}
	text := &waE2E.ExtendedTextMessage{Text: new(" Details "), ContextInfo: ctx}
	e := &events.Message{Info: types.MessageInfo{ID: "one", Timestamp: time.Now(), MessageSource: types.MessageSource{IsFromMe: true, Chat: jid, Sender: jid}}, Message: &waE2E.Message{ExtendedTextMessage: text}}
	if b.normalize(e, "live") != nil {
		t.Fatal("missing device evidence")
	}
	e.Info.DeviceSentMeta = &types.DeviceSentMeta{DestinationJID: b.account}
	e.Info.Sender.Device = 2
	if b.normalize(e, "live") != nil {
		t.Fatal("linked device")
	}
	e.Info.Sender.Device = 0
	msg := b.normalize(e, "live")
	raw, _ := json.Marshal(msg)
	if msg["reply_author"] != b.account || msg["reply_id"] != "prompt" || bytes.Contains(raw, []byte("untrusted")) {
		t.Fatal("wrong quote")
	}
	ctx.StanzaID = new("3EB0012345678901234567")
	text.Text = new("the earlier one")
	if b.normalize(e, "live")["reply_author"] != b.account {
		t.Fatal("lost follow-up")
	}
	ctx.Participant = new("12025550101@s.whatsapp.net")
	if b.normalize(e, "live")["reply_author"] != nil {
		t.Fatal("wrong participant")
	}
	text.ContextInfo = nil
	for _, body := range []string{"Approve", "/aether request", "/ask", " /a test", "note"} {
		text.Text = &body
		if b.normalize(e, "live") != nil {
			t.Fatal("private self note")
		}
	}
	text.Text = new("/a question")
	if b.normalize(e, "live")["device"] != "primary" {
		t.Fatal("command lost")
	}
}

func TestLivePhoneSelfCommand(t *testing.T) {
	s := sampleStream()
	phone, _ := types.ParseJID(s.filter.account)
	lid := types.NewJID("123456789", types.HiddenUserServer)
	s.filter.client = &whatsmeow.Client{Store: &store.Device{ID: &phone, LID: lid}}
	e := (&events.Message{
		Info: types.MessageInfo{
			ID: "command", Timestamp: time.Now(),
			MessageSource: types.MessageSource{IsFromMe: true, Chat: lid, Sender: lid, RecipientAlt: phone},
		},
		RawMessage: &waE2E.Message{Conversation: new("/a /status")},
	}).UnwrapRaw()
	s.receive(e)
	s.receive(&events.OfflineSyncCompleted{})
	e.Info.Sender.Device = 2
	s.receive(e)
	e.Info.Sender.Device = 0
	e.Info.DeviceSentMeta = &types.DeviceSentMeta{DestinationJID: "12025550101@s.whatsapp.net"}
	s.receive(e)
	e.Info.DeviceSentMeta = nil
	e.Info.RecipientAlt = types.NewJID("12025550101", types.DefaultUserServer)
	s.receive(e)
	if len(s.live) != 0 {
		t.Fatal("accepted an unverified command")
	}
	e.Info.RecipientAlt = types.EmptyJID
	for _, jid := range []types.JID{lid, phone} {
		e.Info.Chat, e.Info.Sender = jid, jid
		s.receive(e)
		var msg map[string]any
		if len(s.live) != 1 || json.Unmarshal(<-s.live, &msg) != nil ||
			msg["chat_type"] != "self" || msg["device"] != "primary" || msg["origin"] != "live" ||
			msg["body"] != "/a /status" || msg["author"] != s.filter.account || msg["chat"] != s.filter.account {
			t.Fatal("lost live phone command", jid.Server)
		}
	}
}

func TestOwnerUpload(t *testing.T) {
	s := sampleStream()
	q := ownerRequest{Operation: "3EB0012345678901234567", Size: maxMedia, Chunk: bytes.Repeat([]byte{3}, 256<<10)}
	for q.Offset < maxMedia {
		if s.stage(q) != nil {
			t.Fatal("bounded chunk refused")
		}
		q.Offset += len(q.Chunk)
	}
	if len(s.upload.file.data) != maxMedia || s.stage(q) == nil {
		t.Fatal("excess bytes")
	}
	q.Size++
	q.Offset = 0
	if s.stage(q) == nil {
		t.Fatal("oversized file")
	}
	b := s.filter
	b.stream = s
	raw := json.RawMessage(`{"kind":"owner_reply","operation":"3EB0012345678901234567","text":"sample","chat":"other"}`)
	h := b.current
	h.ID++
	if b.ownerReply(frame{h, raw}) == nil {
		t.Fatal("recipient override")
	}
	h.Generation++
	if b.ownerReply(frame{h, raw}) == nil {
		t.Fatal("superseded generation")
	}
}
