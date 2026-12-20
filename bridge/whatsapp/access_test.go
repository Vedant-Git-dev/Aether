package main

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func TestScopeFence(t *testing.T) {
	b, _, _ := harness()
	b.client = &whatsmeow.Client{}
	b.mode = "personal"
	b.account = "12025550100@s.whatsapp.net"
	chat := "12025550101@s.whatsapp.net"
	filter := true
	s := scope{"scope", b.account, b.mode, b.account, &filter, []string{chat, "11@lid"}, []string{"1@g.us"}}
	apply := func(rev int64) error {
		raw, _ := json.Marshal(s)
		return b.apply(frame{header{1, b.current.ID + 1, b.current.Generation, &rev}, raw})
	}
	if apply(1) != nil || apply(1) == nil {
		t.Fatal("scope revision")
	}
	transfer := b.current
	if !b.allows(transfer, b.account, "group", "1@g.us") || !b.allows(transfer, b.account, "direct", chat) || !b.allows(transfer, b.account, "direct", "11@lid") {
		t.Fatal("missing authorized chat")
	}
	if b.allows(transfer, b.account, "direct", "442025550101@s.whatsapp.net") || b.allows(transfer, b.account, "group", "2@g.us") || b.allows(transfer, chat, "direct", chat) {
		t.Fatal("wrong identity")
	}
	s.Groups = []string{}
	if apply(2) != nil || b.allows(transfer, b.account, "direct", chat) || b.allows(b.current, b.account, "group", "1@g.us") {
		t.Fatal("stale access")
	}
	filter = false
	if apply(3) != nil || !b.allows(b.current, b.account, "direct", "442025550101@s.whatsapp.net") || b.allows(b.current, b.account, "direct", b.account) {
		t.Fatal("open access")
	}
}

func TestPrivateChallenge(t *testing.T) {
	for _, personal := range []bool{true, false} {
		jid := types.NewJID("12025550100", types.DefaultUserServer)
		owner := jid.String()
		code := "synthetic"
		e := enrollment{owner: owner, personal: personal, issued: time.Now(), code: code}
		msg := &events.Message{Message: &waE2E.Message{Conversation: &code}}
		msg.Info = types.MessageInfo{ID: "one", Timestamp: e.issued, MessageSource: types.MessageSource{IsFromMe: personal, Sender: jid, Chat: jid}}
		if personal {
			e.receive(msg)
			if e.proved {
				t.Fatal("ambiguous self echo")
			}
			msg.Info.DeviceSentMeta = &types.DeviceSentMeta{DestinationJID: owner}
			msg.Info.Sender.Device = 2
			e.receive(msg)
			if e.proved {
				t.Fatal("linked device echo")
			}
			msg.Info.Sender.Device = 0
		}
		msg.Info.IsGroup = true
		e.receive(msg)
		msg.Info.IsGroup = false
		msg.IsEdit = true
		e.receive(msg)
		msg.IsEdit = false
		msg.Info.Timestamp = e.issued.Add(-time.Minute)
		e.receive(msg)
		if e.proved {
			t.Fatal("untrusted proof")
		}
		msg.Info.Timestamp = e.issued
		e.receive(msg)
		if !e.proved {
			t.Fatal("private proof")
		}
	}
}

func TestPendingKeys(t *testing.T) {
	s := pending()
	ctx := context.Background()
	batch, err := s.GetOrGenPreKeys(ctx, 10)
	if err != nil || len(batch) != 10 {
		t.Fatal("prekeys")
	}
	key, err := s.GetPreKey(ctx, batch[2].KeyID)
	if err != nil || *key.Priv != *batch[2].Priv {
		t.Fatal("prekey restore")
	}
	if s.PutIdentity(ctx, "one", [32]byte{1}) != nil || s.PutIdentity(ctx, "one", [32]byte{2}) == nil {
		t.Fatal("identity changed")
	}
	if _, err = s.GetOrGenPreKeys(ctx, 10000); err == nil {
		t.Fatal("unbounded prekeys")
	}
}
