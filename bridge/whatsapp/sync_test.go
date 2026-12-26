package main

import (
	"bytes"
	"compress/zlib"
	"context"
	"encoding/json"
	"io"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waSyncAction"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func sampleStream() *stream {
	b, _, _ := harness()
	b.account = "12025550100@s.whatsapp.net"
	b.mode = "personal"
	b.scope = &scope{Account: b.account, Mode: b.mode, Filtering: new(true), Direct: []string{"12025550101@s.whatsapp.net"}, Groups: []string{"1@g.us"}}
	return &stream{client: &whatsmeow.Client{}, filter: b, fresh: &b.fresh, live: make(chan json.RawMessage, 1), pages: make(chan json.RawMessage, 1), ctx: context.Background()}
}
func TestStreamScopeAndOrigin(t *testing.T) {
	s := sampleStream()
	jid := types.NewJID("12025550101", types.DefaultUserServer)
	msg := &events.Message{Info: types.MessageInfo{ID: "a", Timestamp: time.Now(), MessageSource: types.MessageSource{Chat: jid, Sender: jid}},
		Message: &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: new("sample"), ContextInfo: &waE2E.ContextInfo{StanzaID: new("reply"), QuotedMessage: &waE2E.Message{Conversation: new("never copy")}}}}}
	s.receive(msg)
	raw := <-s.live
	if bytes.Contains(raw, []byte("never copy")) || !bytes.Contains(raw, []byte(`"origin":"unknown"`)) {
		t.Fatal("unsafe pre-sync event")
	}
	s.fresh.Store(true)
	msg.Info.Chat = types.NewJID("442025550101", types.DefaultUserServer)
	s.receive(msg)
	if len(s.live) > 0 {
		t.Fatal("unlisted chat")
	}
	msg.Info.Chat = types.NewJID("1", types.GroupServer)
	msg.Info.IsGroup = true
	s.receive(msg)
	if !bytes.Contains(<-s.live, []byte(`"origin":"live"`)) {
		t.Fatal("missing live group observation")
	}
	msg.IsViewOnce = true
	s.receive(msg)
	if bytes.Contains(<-s.live, []byte("sample")) {
		t.Fatal("view-once leak")
	}
	msg.IsViewOnce = false
	msg.Message = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{DirectPath: new("/media"), FileLength: new(uint64(10)), FileSHA256: bytes.Repeat([]byte{1}, 32), FileEncSHA256: make([]byte, 32), MediaKey: make([]byte, 32)}}
	s.receive(msg)
	if !bytes.Contains(<-s.live, []byte("digest")) {
		t.Fatal("descriptor absent")
	}
}
func TestStreamUsesConnectionSyncState(t *testing.T) {
	b := sampleStream().filter
	b.client = &whatsmeow.Client{}
	b.openStream()
	defer b.closeStream()
	jid := types.NewJID("12025550101", types.DefaultUserServer)
	msg := &events.Message{Info: types.MessageInfo{ID: "a", Timestamp: time.Now(), MessageSource: types.MessageSource{Chat: jid, Sender: jid}}, Message: &waE2E.Message{Conversation: new("sample")}}
	// Only the connection handler saw the event during stream registration.
	for _, fresh := range []bool{true, false} {
		b.fresh.Store(fresh)
		if !b.stream.receive(msg) || len(b.stream.live) != 1 || bytes.Contains(<-b.stream.live, []byte(`"origin":"live"`)) != fresh {
			t.Fatal("stream missed connection state", fresh)
		}
	}
	for range liveCapacity {
		if !b.stream.receive(msg) {
			t.Fatal("lost burst message")
		}
	}
	if b.stream.gap.Load() || b.stream.receive(msg) || !b.stream.gap.Load() {
		t.Fatal("overflow should signal a gap and withhold acknowledgment")
	}
	<-b.stream.live
	if !b.stream.receive(msg) {
		t.Fatal("polling did not restore capacity")
	}
}

func compressed(data []byte) []byte {
	var out bytes.Buffer
	w := zlib.NewWriter(&out)
	_, _ = w.Write(data)
	_ = w.Close()
	return out.Bytes()
}
func TestHistoryBounds(t *testing.T) {
	s := sampleStream()
	if s.decodeHistory(compressed(make([]byte, (2<<20)+1))) == nil {
		t.Fatal("accepted oversized expansion")
	}
	history := &waHistorySync.HistorySync{SyncType: waHistorySync.HistorySync_FULL.Enum()}
	for _, id := range []string{"442025550101@s.whatsapp.net", "12025550101@s.whatsapp.net"} {
		w := &waWeb.WebMessageInfo{Key: &waCommon.MessageKey{ID: new("historical"), RemoteJID: &id}, MessageTimestamp: new(uint64(100)), Message: &waE2E.Message{Conversation: new("sample")}}
		history.Conversations = append(history.Conversations, &waHistorySync.Conversation{ID: &id, Messages: []*waHistorySync.HistorySyncMsg{{Message: w}}})
	}
	data, err := proto.Marshal(history)
	if err != nil || s.decodeHistory(compressed(data)) != nil || len(s.pages) != 1 {
		t.Fatal("history parse")
	}
	raw := <-s.pages
	if !bytes.Contains(raw, []byte(`"origin":"history"`)) || bytes.Contains(raw, []byte("442025550101")) {
		t.Fatal("history scope")
	}
}
func TestBoundedSink(t *testing.T) {
	var file whatsmeow.File = &sink{limit: maxMedia + 26}
	if _, err := io.CopyN(file, bytes.NewReader(make([]byte, maxMedia+26)), maxMedia+26); err != nil {
		t.Fatal(err)
	}
	if _, err := file.Write([]byte{1}); err == nil {
		t.Fatal("excess byte")
	}
	if file.Truncate(8) != nil {
		t.Fatal("truncate")
	}
	if _, err := file.WriteAt([]byte("test"), 0); err != nil {
		t.Fatal(err)
	}
	_, _ = file.Seek(0, io.SeekStart)
	data, err := io.ReadAll(file)
	if err != nil || len(data) != 8 || string(data[:4]) != "test" {
		t.Fatal("seek")
	}
}

func TestEarlyHistoryIsBounded(t *testing.T) {
	s := &stream{history: make(chan *waE2E.HistorySyncNotification, 1)}
	m := &events.Message{Message: &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{HistorySyncNotification: &waE2E.HistorySyncNotification{}}}}
	if !s.queueHistory(m) || len(s.history) != 0 {
		t.Fatal("untrusted notification")
	}
	m.Info.IsFromMe = true
	s.gap.Store(false)
	if !s.queueHistory(m) || len(s.history) != 1 || s.gap.Load() {
		t.Fatal("missing bootstrap")
	}
	s.queueHistory(m)
	if !s.gap.Load() {
		t.Fatal("unreported gap")
	}
}

func TestPersonalContactNames(t *testing.T) {
	s := sampleStream()
	s.filter.session = pending()
	jid := "12025550101@s.whatsapp.net"
	other := "12025550102@s.whatsapp.net"
	h := &waHistorySync.HistorySync{SyncType: waHistorySync.HistorySync_FULL.Enum(),
		InlineContacts: []*waHistorySync.InlineContact{{PnJID: &jid, FullName: new("Sam")}},
		Conversations:  []*waHistorySync.Conversation{{ID: &other, Name: new("Filtered")}}}
	data, err := proto.Marshal(h)
	if err != nil || s.decodeHistory(compressed(data)) != nil {
		t.Fatal("history")
	}
	s.filter.session.rememberContact(jid, "Replacement", "", false)
	s.filter.session.rememberContact("111@g.us", "Group", "", true)
	if names := s.filter.session.keys.Contacts; len(names) != 1 || names[jid] != "Sam" {
		t.Fatal("unexpected names")
	}
	s.filter.mode = "dedicated"
	s.filter.session = pending()
	if s.decodeHistory(compressed(data)) != nil || len(s.filter.session.keys.Contacts) != 0 {
		t.Fatal("dedicated contacts")
	}
}

func TestContactUpdates(t *testing.T) {
	s := pending()
	s.personal = true
	jid := types.NewJID("12025550101", types.DefaultUserServer)
	if s.PutAllContactNames(t.Context(), []store.ContactEntry{{JID: jid, FirstName: "Sam", FullName: "Sam Hill"}}) != nil || s.keys.Contacts[jid.String()] != "Sam Hill" {
		t.Fatal("saved contact")
	}
	if s.PutContactName(t.Context(), jid, "", "") != nil || len(s.keys.Contacts) != 0 {
		t.Fatal("removed contact")
	}
	s.personal = false
	if s.PutContactName(t.Context(), jid, "Sam", "") != nil || len(s.keys.Contacts) != 0 {
		t.Fatal("dedicated contact")
	}
}

func TestMappedPersonalMessage(t *testing.T) {
	b := sampleStream().filter
	b.session = pending()
	b.session.personal = true
	lid := types.NewJID("8888", types.HiddenUserServer)
	pn := types.NewJID("12025550101", types.DefaultUserServer)
	e := &events.Message{Info: types.MessageInfo{ID: "sample", PushName: "Sam", Timestamp: time.Now(), MessageSource: types.MessageSource{Chat: lid, Sender: lid}}, Message: &waE2E.Message{Conversation: new("test")}}
	if b.normalize(e, "live") != nil {
		t.Fatal("unknown alias")
	}
	e.Info.SenderAlt = pn
	msg := b.normalize(e, "live")
	if msg["chat"] != pn.String() || msg["author"] != pn.String() || b.session.keys.Contacts[pn.String()] != "Sam" {
		t.Fatal("missing mapped message")
	}
	if b.session.PutLIDMapping(t.Context(), lid, pn) != nil {
		t.Fatal("mapping")
	}
	e.Info.SenderAlt = types.NewJID("12025550102", types.DefaultUserServer)
	if b.normalize(e, "live") != nil {
		t.Fatal("conflicting alias")
	}
	if b.session.PutContactName(t.Context(), lid, "Sam", "Sam Hill") != nil || b.session.keys.Contacts[pn.String()] != "Sam Hill" {
		t.Fatal("saved name")
	}
}

func TestContactSyncStore(t *testing.T) {
	s := pending()
	ctx := t.Context()
	key := store.AppStateSyncKey{Data: make([]byte, 32)}
	id := []byte{255, 0}
	if s.PutAppStateSyncKey(ctx, id, key) == nil {
		t.Fatal("dedicated key")
	}
	s.personal = true
	if s.PutAppStateSyncKey(ctx, id, key) != nil {
		t.Fatal("key")
	}
	data, err := json.Marshal(s.keys)
	restored := pending()
	restored.personal = true
	if err != nil || json.Unmarshal(data, &restored.keys) != nil {
		t.Fatal("restore")
	}
	got, err := restored.GetAppStateSyncKey(ctx, id)
	if err != nil || got == nil || !bytes.Equal(got.Data, key.Data) {
		t.Fatal("missing key")
	}
	key.Data[0] = 1
	if restored.PutAppStateSyncKey(ctx, id, key) == nil {
		t.Fatal("replaced key")
	}
	if _, _, err := s.GetAppStateVersion(ctx, "regular"); err == nil {
		t.Fatal("unrelated collection")
	}
	mac := store.AppStateMutationMAC{IndexMAC: make([]byte, 32), ValueMAC: make([]byte, 32)}
	if s.PutAppStateVersion(ctx, contactCollection, 1, [128]byte{1}) != nil || s.PutAppStateMutationMACs(ctx, contactCollection, 1, []store.AppStateMutationMAC{mac}) != nil {
		t.Fatal("snapshot")
	}
	if v, h, err := s.GetAppStateVersion(ctx, contactCollection); err != nil || v != 1 || h[0] != 1 {
		t.Fatal("version")
	}
	if m, err := s.GetAppStateMutationMAC(ctx, contactCollection, mac.IndexMAC); err != nil || !bytes.Equal(m, mac.ValueMAC) {
		t.Fatal("mutation")
	}
	if s.DeleteAppStateMutationMACs(ctx, contactCollection, [][]byte{mac.IndexMAC}) != nil || len(s.contacts.macs) != 0 || s.DeleteAppStateVersion(ctx, contactCollection) != nil {
		t.Fatal("clear")
	}
}

func TestPersonalDirectoryBeforeFiltering(t *testing.T) {
	b := sampleStream().filter
	b.scope.Direct = nil
	s := pending()
	b.session = s
	lid := types.NewJID("452345", types.HiddenUserServer)
	pn := types.NewJID("12025550104", types.DefaultUserServer)
	event := &events.AppState{Index: []string{appstate.IndexLIDContact, lid.String()}, SyncActionValue: &waSyncAction.SyncActionValue{LidContactAction: &waSyncAction.LidContactAction{FullName: new("Alex")}}}
	s.contactEvent(event)
	if len(s.keys.Contacts) != 0 {
		t.Fatal("dedicated directory")
	}
	s.personal = true
	s.contactEvent(event)
	s.contactEvent(&events.AppState{Index: []string{appstate.IndexOutContact, "12025550103@s.whatsapp.net"}, SyncActionValue: &waSyncAction.SyncActionValue{OutContactAction: &waSyncAction.OutContactAction{FirstName: new("Casey")}}})
	s.rememberContact(b.account, "Owner", "", true)
	s.rememberContact("555@lid", "Owner", "", true)
	names := s.contactNames(b.account, "555@lid")
	if len(names) != 2 || names[lid.String()] != "Alex" || names["12025550103@s.whatsapp.net"] != "Casey" || b.allows(b.current, b.account, "direct", lid.String()) {
		t.Fatal("directory changed access or lost contacts")
	}
	if s.PutContactName(t.Context(), lid, "", "Alex Hill") != nil || s.PutLIDMapping(t.Context(), lid, pn) != nil {
		t.Fatal("mapping")
	}
	names = s.contactNames(b.account, "555@lid")
	if len(names) != 2 || names[pn.String()] != "Alex Hill" {
		t.Fatal("late mapping")
	}
	if s.PutContactName(t.Context(), pn, "", "") != nil || len(s.contactNames(b.account, "555@lid")) != 1 {
		t.Fatal("removed alias retained")
	}
	b.scope.Direct = []string{lid.String()}
	if b.contactAddress(lid, pn.String()) != lid.String() {
		t.Fatal("lost verified address")
	}
}
