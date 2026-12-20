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
	defer b.closeStream()
	b.mode = "personal"
	b.account = "12025550100@s.whatsapp.net"
	chat := "12025550101@s.whatsapp.net"
	filter := true
	s := scope{"scope", b.account, b.mode, b.account, &filter, []string{chat, "11@lid"}, []string{"1@g.us"}}
	apply := func(rev int64) error {
		raw, _ := json.Marshal(s)
		return b.apply(frame{header{1, b.current.ID + 1, b.current.Generation, &rev}, raw})
	}
	if apply(1) != nil || b.stream == nil || apply(1) == nil {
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

	jid := types.NewJID("12025550100", types.DefaultUserServer)
	owner := jid.String()
	code := "synthetic"
	e := enrollment{owner: owner, issued: time.Now(), code: code}
	msg := &events.Message{Message: &waE2E.Message{Conversation: &code}}
	msg.Info = types.MessageInfo{ID: "one", Timestamp: e.issued, MessageSource: types.MessageSource{IsFromMe: true, Sender: jid, Chat: jid}}
	e.receive(msg)
	if e.proved {
		t.Fatal("self echo")
	}
	msg.Info.IsFromMe = false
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

func TestPersonalConfirmation(t *testing.T) {
	confirm := pairCommand{Kind: "confirm", Mode: "personal"}
	if confirm.validStep(false) || !confirm.validStep(true) {
		t.Fatal("account scan required")
	}
	confirm.Mode = "dedicated"
	if confirm.validStep(true) {
		t.Fatal("dedicated owner proof required")
	}
	challenge := pairCommand{Kind: "challenge", Mode: "personal", Code: "0123456789abcdef"}
	if challenge.validStep(true) {
		t.Fatal("personal challenge")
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

func TestDeviceStores(t *testing.T) {
	ctx := context.Background()
	s := pending()
	batch, err := s.GetOrGenPreKeys(ctx, 812)
	if err != nil || len(batch) != 812 {
		t.Fatal("initial prekey upload")
	}
	retry, err := s.GetOrGenPreKeys(ctx, 812)
	if err != nil || retry[0].KeyID != batch[0].KeyID || s.MarkPreKeysAsUploaded(ctx, batch[811].KeyID) != nil {
		t.Fatal("prekey retry")
	}
	pn := types.NewJID("12025550100", types.DefaultUserServer)
	lid := types.NewJID("123", types.HiddenUserServer)
	if s.PutLIDMapping(ctx, lid, pn) != nil {
		t.Fatal("address lookup")
	}
	pn.Device = 3
	lid.Device = 3
	aliases, err := s.GetManyLIDsForPNs(ctx, []types.JID{pn})
	if err != nil || aliases[pn] != lid {
		t.Fatal("device mapping")
	}
	a, b := pn.SignalAddress().String(), lid.SignalAddress().String()
	if s.PutManySessions(ctx, map[string][]byte{a: {1}}) != nil || s.PutSenderKey(ctx, "group", a, []byte{2}) != nil || s.MigratePNToLID(ctx, pn, lid) != nil {
		t.Fatal("session migration")
	}
	sessions, err := s.GetManySessions(ctx, []string{a, b})
	sender, err2 := s.GetSenderKey(ctx, "group", b)
	if err != nil || err2 != nil || len(sessions) != 2 || sessions[a] != nil || len(sessions[b]) != 1 || len(sender) != 1 {
		t.Fatal("session lookup")
	}
	record := synthetic()
	record.Enrollment = &s.keys
	raw, err := json.Marshal(record)
	if err != nil || len(raw) > 384<<10 {
		t.Fatal("device snapshot")
	}
}
