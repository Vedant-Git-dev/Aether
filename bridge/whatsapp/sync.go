package main

import (
	"bytes"
	"compress/zlib"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"sort"
	"strings"
	"sync/atomic"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

type query struct {
	Kind, Account, Chat, Cursor, Ref string
	ChatType                         string `json:"chat_type"`
	History                          bool
	Offset                           int
}

// Limit queued payloads to 8 MiB even at the 128 KiB message limit.
const liveCapacity = 64

type stream struct {
	fresh       *atomic.Bool
	receipts    evidence
	client      *whatsmeow.Client
	ctx         context.Context
	cancel      context.CancelFunc
	handler     uint32
	live, pages chan json.RawMessage
	history     chan *waE2E.HistorySyncNotification
	gap         atomic.Bool
	file        *transfer
	upload      *ownerUpload
	filter      *bridge
}

func (b *bridge) closeStream() {
	if s := b.stream; s != nil {
		s.cancel()
		s.client.RemoveEventHandler(s.handler)
		b.stream = nil
	}
}

func (b *bridge) holdHistory() {
	s := &stream{history: make(chan *waE2E.HistorySyncNotification, 1)}
	b.early = s
	s.handler = b.client.AddEventHandler(func(event any) {
		if msg, ok := event.(*events.Message); ok {
			s.queueHistory(msg)
		}
	})
}

func (b *bridge) openStream() {
	b.closeStream()
	ctx, cancel := context.WithCancel(context.Background())
	s := &stream{client: b.client, ctx: ctx, cancel: cancel, fresh: &b.fresh, live: make(chan json.RawMessage, liveCapacity), pages: make(chan json.RawMessage, 1), history: make(chan *waE2E.HistorySyncNotification, 1),
		filter: &bridge{client: b.client, session: b.session, scope: b.scope, current: b.current, account: b.account, mode: b.mode}}
	b.stream = s
	s.handler = b.client.AddEventHandlerWithSuccessStatus(s.receive)
	if early := b.early; early != nil {
		b.client.RemoveEventHandler(early.handler)
		b.early = nil
		if early.gap.Load() {
			s.gap.Store(true)
		}
		select {
		case n := <-early.history:
			select {
			case s.history <- n:
			default:
				s.gap.Store(true)
			}
		default:
		}
	}
	go s.importHistory()
}
func (s *stream) receive(event any) bool {
	if r, ok := event.(*events.Receipt); ok {
		s.recordReceipt(r)
		return true
	}
	m, ok := event.(*events.Message)
	if !ok || s.ctx.Err() != nil {
		return true
	}
	if s.queueHistory(m) {
		return true
	}
	origin := "unknown"
	if s.fresh.Load() && m.SourceWebMsg == nil && m.RetryCount == 0 && m.UnavailableRequestID == "" {
		origin = "live"
	}
	msg := s.filter.normalize(m, origin)
	if msg == nil {
		return true
	}
	raw, err := json.Marshal(msg)
	if err != nil || len(raw) > 128<<10 {
		s.gap.Store(true)
		return true
	}
	// Synchronous acknowledgments let the parent drain a burst. Never hold
	// the event dispatcher indefinitely if the parent stops polling.
	select {
	case s.live <- raw:
		return true
	case <-s.ctx.Done():
		return false
	case <-time.After(500 * time.Millisecond):
		s.gap.Store(true)
		return false
	}
}

func (s *stream) queueHistory(m *events.Message) bool {
	if n := m.Message.GetProtocolMessage().GetHistorySyncNotification(); n != nil {
		if !m.Info.IsFromMe || m.Info.Sender.Device != 0 || len(n.GetInitialHistBootstrapInlinePayload()) > 2<<20 || n.GetFileLength() > 2<<20 {
			s.gap.Store(true)
			return true
		}
		select {
		case s.history <- n:
		default:
			s.gap.Store(true)
		}
		return true
	}
	return false
}

func (b *bridge) contactAddress(jid types.JID, alternate string) string {
	id := jid.ToNonAD().String()
	if b.mode != "personal" || b.session == nil || !lidJID.MatchString(id) {
		return id
	}
	pn, _ := b.session.GetPNForLID(context.Background(), jid)
	if !pn.IsEmpty() {
		if alternate != "" && alternate != pn.ToNonAD().String() {
			return ""
		}
		alternate = pn.ToNonAD().String()
	}
	if phoneJID.MatchString(alternate) && alternate != b.account {
		if b.allows(b.current, b.account, "direct", id) && !b.allows(b.current, b.account, "direct", alternate) {
			return id
		}
		return alternate
	}
	return id
}

func (b *bridge) primaryDestination(e *events.Message, origin, chat, ownLID string) bool {
	if meta := e.Info.DeviceSentMeta; meta != nil {
		return meta.DestinationJID == chat || chat == b.account && ownLID != "" && meta.DestinationJID == ownLID
	}
	if origin != "live" || b.mode != "personal" || e.Info.IsGroup || chat != b.account || e.RawMessage == nil || e.RawMessage != e.Message {
		return false
	}
	alt := e.Info.RecipientAlt.ToNonAD().String()
	return alt == "" || alt == b.account || alt == ownLID
}

func (b *bridge) normalize(e *events.Message, origin string) map[string]any {
	i, m := e.Info, e.Message
	chat, author := i.Chat.ToNonAD().String(), i.Sender.ToNonAD().String()
	kind, direction, device := "direct", "incoming", "external"
	if i.IsGroup {
		kind = "group"
	}
	ownLID := ""
	if b.client != nil && b.client.Store != nil {
		ownLID = b.client.Store.GetLID().ToNonAD().String()
	}
	if i.IsFromMe {
		direction, device = "outgoing", "unknown"
		if ownLID != "" && chat == ownLID {
			chat = b.account
		}
		if ownLID != "" && author == ownLID {
			author = b.account
		}
		if i.Sender.Device == 0 && b.primaryDestination(e, origin, chat, ownLID) {
			device = "primary"
		}
	}
	if !i.IsGroup && chat != ownLID && lidJID.MatchString(chat) {
		if !i.IsFromMe && author != chat {
			return nil
		}
		alt := i.SenderAlt
		if i.IsFromMe {
			alt = i.RecipientAlt
		}
		chat = b.contactAddress(i.Chat, alt.ToNonAD().String())
		if !i.IsFromMe {
			author = chat
		}
	}
	if i.IsFromMe && chat == b.account && !i.IsGroup && b.mode == "personal" && device == "primary" {
		kind = "self"
	} else if !b.allows(b.current, b.account, kind, chat) {
		return nil
	}
	if m == nil || i.Multicast || i.ID == "" || i.Timestamp.Unix() <= 0 || !phoneJID.MatchString(author) && !lidJID.MatchString(author) || i.IsFromMe != (author == b.account) || kind == "direct" && !i.IsFromMe && author != chat {
		return nil
	}
	flags := []string{}
	var edited int64
	p := m.GetProtocolMessage()
	if p == nil && e.SourceWebMsg != nil {
		p = e.RawMessage.GetProtocolMessage()
	}
	if p != nil {
		key := p.GetKey()
		if key.GetID() == "" || key.GetRemoteJID() != "" && key.GetRemoteJID() != chat && key.GetRemoteJID() != i.Chat.ToNonAD().String() {
			return nil
		}
		i.ID = key.GetID()
		switch p.GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			flags = append(flags, "revoked")
			m = nil
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			flags = append(flags, "edited")
			edited = p.GetTimestampMS()
			m = p.GetEditedMessage()
		default:
			return nil
		}
	} else if e.IsEdit || i.Edit != "" {
		return nil
	}
	text := m.GetConversation()
	var ctx *waE2E.ContextInfo
	var file attachment
	name := ""
	once := e.IsViewOnce || e.IsViewOnceV2 || e.IsViewOnceV2Extension
	switch {
	case m.GetExtendedTextMessage() != nil:
		a := m.GetExtendedTextMessage()
		text, ctx, once = a.GetText(), a.GetContextInfo(), once || a.GetViewOnce()
	case m.GetImageMessage() != nil:
		a := m.GetImageMessage()
		file, text, ctx, once = a, a.GetCaption(), a.GetContextInfo(), once || a.GetViewOnce()
	case m.GetVideoMessage() != nil:
		a := m.GetVideoMessage()
		file, text, ctx, once = a, a.GetCaption(), a.GetContextInfo(), once || a.GetViewOnce()
	case m.GetAudioMessage() != nil:
		a := m.GetAudioMessage()
		file, ctx, once = a, a.GetContextInfo(), once || a.GetViewOnce()
	case m.GetStickerMessage() != nil:
		a := m.GetStickerMessage()
		file, ctx = a, a.GetContextInfo()
	case m.GetDocumentMessage() != nil:
		a := m.GetDocumentMessage()
		file, text, ctx, name = a, a.GetCaption(), a.GetContextInfo(), a.GetFileName()
	}
	if ctx.GetQuotedMessage() != nil && ctx.GetStanzaID() == "" {
		return nil
	}
	if ctx.GetIsForwarded() || ctx.GetForwardingScore() > 0 || e.IsBotForwarded {
		flags = append(flags, "forwarded")
	}
	if kind == "self" {
		fields := strings.Fields(text)
		command := len(fields) > 0 && fields[0] == "/a" && strings.HasPrefix(text, "/a")
		decision := false
		switch strings.ToLower(strings.TrimSpace(text)) {
		case "approve", "deny", "details", "revise", "discard":
			decision = ctx.GetStanzaID() != ""
		}
		if !command && !decision && !ownerID.MatchString(ctx.GetStanzaID()) {
			return nil
		}
	}
	if kind == "self" && file != nil {
		return nil
	}
	files := []any{}
	if once || e.IsEphemeral || ctx.GetExpiration() != 0 || e.SourceWebMsg.GetEphemeralDuration() != 0 || e.SourceWebMsg.GetEphemeralExpirationTimestamp() != 0 {
		flags = append(flags, "disappearing")
		text = ""
	} else if file != nil {
		flags = append(flags, "caption")
		if desc := describe(b.account, chat, name, file); desc != nil {
			files = append(files, desc)
		} else if text == "" {
			text = "Attachment unavailable"
		}
	} else if text == "" && len(flags) == 0 {
		return nil
	}
	if b.mode == "personal" && b.session != nil && kind == "direct" && !i.IsFromMe && len(flags) == 0 {
		b.session.rememberContact(chat, i.PushName, "", false)
	}
	var reply, replyAuthor any
	if ctx.GetStanzaID() != "" {
		reply = ctx.GetStanzaID()
		sameChat := ctx.GetRemoteJID() == "" || ctx.GetRemoteJID() == chat || kind == "self" && ctx.GetRemoteJID() == ownLID
		own := ctx.GetParticipant() == b.account || ownLID != "" && ctx.GetParticipant() == ownLID
		if ctx.GetQuotedMessage() != nil && sameChat && own {
			replyAuthor = b.account
		}
	}
	return map[string]any{
		"kind": "message", "account": b.account, "chat_type": kind, "chat": chat,
		"author": author, "device": device, "origin": origin, "direction": direction,
		"message_id": i.ID, "timestamp": i.Timestamp.Unix(), "body": text, "flags": flags,
		"attachments": files, "reply_id": reply, "reply_author": replyAuthor, "edited_at": edited,
	}
}

type cursor struct {
	ID  string
	At  int64
	Own bool
}

func (s *stream) importHistory() {
	for {
		select {
		case <-s.ctx.Done():
			return
		case n := <-s.history:
			data := n.GetInitialHistBootstrapInlinePayload()
			if len(data) == 0 {
				f := &sink{limit: (2 << 20) + 26}
				ctx, cancel := context.WithTimeout(s.ctx, 45*time.Second)
				ok := validMedia(n) && s.client.DownloadToFile(ctx, n, f) == nil
				cancel()
				if !ok {
					s.gap.Store(true)
					continue
				}
				data = f.data
			}
			if s.decodeHistory(data) != nil {
				s.gap.Store(true)
			}
		}
	}
}
func (s *stream) decodeHistory(data []byte) error {
	r, err := zlib.NewReader(bytes.NewReader(data))
	if err != nil {
		return invalid
	}
	defer r.Close()
	raw, err := io.ReadAll(io.LimitReader(r, (2<<20)+1))
	var history waHistorySync.HistorySync
	if err != nil || len(raw) > 2<<20 || (proto.UnmarshalOptions{RecursionLimit: 32, DiscardUnknown: true}).Unmarshal(raw, &history) != nil {
		return invalid
	}
	phones := map[string]string{}
	if s.filter.mode == "personal" && s.filter.session != nil {
		for _, m := range history.GetPhoneNumberToLidMappings() {
			lid, pn := m.GetLidJID(), m.GetPnJID()
			if !lidJID.MatchString(lid) || !phoneJID.MatchString(pn) || len(phones) >= 2048 {
				continue
			}
			if prior, ok := phones[lid]; ok && prior != pn {
				phones[lid] = "invalid"
			} else {
				phones[lid] = pn
			}
		}
		for _, p := range history.GetPushnames() {
			if jid, err := types.ParseJID(p.GetID()); err == nil {
				s.filter.session.rememberContact(s.filter.contactAddress(jid, phones[p.GetID()]), p.GetPushname(), "", false)
			}
		}
		for _, c := range history.GetInlineContacts() {
			id := c.GetPnJID()
			if !phoneJID.MatchString(id) {
				id = c.GetLidJID()
			}
			s.filter.session.rememberContact(id, c.GetFullName(), c.GetFirstName(), true)
		}
	}
	for _, c := range history.GetConversations() {
		jid, err := types.ParseJID(c.GetID())
		if err != nil || c.GetEphemeralExpiration() != 0 {
			continue
		}
		kind := "direct"
		if jid.Server == types.GroupServer {
			kind = "group"
		}
		pn := c.GetPnJID()
		if mapped := phones[c.GetID()]; mapped != "" {
			if mapped == "invalid" || pn != "" && pn != mapped {
				continue
			}
			pn = mapped
		}
		chat := s.filter.contactAddress(jid, pn)
		if chat != c.GetID() {
			if !phoneJID.MatchString(chat) {
				continue
			}
			jid, _ = types.ParseJID(chat)
		}
		if !s.filter.allows(s.filter.current, s.filter.account, kind, chat) {
			continue
		}
		if kind == "direct" && s.filter.mode == "personal" && s.filter.session != nil {
			s.filter.session.rememberContact(chat, c.GetName(), c.GetDisplayName(), false)
		}
		entries := c.GetMessages()
		sort.SliceStable(entries, func(i, j int) bool {
			return entries[i].GetMessage().GetMessageTimestamp() > entries[j].GetMessage().GetMessageTimestamp()
		})
		var batch []json.RawMessage
		var size int
		var boundary cursor
		flush := func(final bool) error {
			if len(batch) == 0 {
				return nil
			}
			ref, _ := json.Marshal(boundary)
			older := history.GetSyncType() != waHistorySync.HistorySync_ON_DEMAND || len(entries) >= 50
			page, err := json.Marshal(map[string]any{
				"kind": "page", "account": s.filter.account, "chat": chat, "chat_type": kind,
				"messages": batch, "cursor": base64.RawStdEncoding.EncodeToString(ref),
				"more": !final || older, "request": final && older,
			})
			if err != nil || len(page) > maxFrame-256 {
				return invalid
			}
			select {
			case s.pages <- page:
			case <-s.ctx.Done():
				return invalid
			}
			batch = nil
			size = 0
			return nil
		}
		for _, item := range entries {
			w := item.GetMessage()
			if w == nil || w.GetKey().GetRemoteJID() != "" && w.GetKey().GetRemoteJID() != c.GetID() {
				continue
			}
			event, err := s.client.ParseWebMessage(jid, w)
			if err != nil {
				s.gap.Store(true)
				continue
			}
			msg := s.filter.normalize(event, "history")
			if msg == nil {
				continue
			}
			encoded, err := json.Marshal(msg)
			if err != nil || len(encoded) > 128<<10 || len(event.Info.ID) > 256 {
				s.gap.Store(true)
				continue
			}
			if len(batch) >= 16 || size+len(encoded) > 256<<10 {
				if err = flush(false); err != nil {
					return err
				}
			}
			batch = append(batch, encoded)
			size += len(encoded)
			boundary = cursor{event.Info.ID, event.Info.Timestamp.Unix(), event.Info.IsFromMe}
		}
		if err = flush(true); err != nil {
			return err
		}
	}
	return nil
}

func (b *bridge) readChat(f frame) error {
	var q query
	if b.stream == nil || !b.matches(f.header) || f.ID <= b.current.ID || decode(f.Payload, &q) != nil || q.Account != b.account {
		return invalid
	}
	b.current = f.header
	s := b.stream
	switch q.Kind {
	case "poll":
		select {
		case msg := <-s.live:
			return b.write(msg)
		default:
		}
		if q.History {
			select {
			case page := <-s.pages:
				return b.write(page)
			default:
			}
		}
		return b.write(map[string]any{"kind": "idle", "gap": s.gap.Swap(false), "receipts": s.receipts.takeChange()})
	case "fetch":
		return b.fetch(q)
	case "older":
		if !b.allows(f.header, q.Account, q.ChatType, q.Chat) {
			return invalid
		}
		if q.Cursor == "" {
			return b.write(map[string]any{"kind": "idle", "gap": true})
		}
		data, err := base64.RawStdEncoding.DecodeString(q.Cursor)
		var c cursor
		if err != nil || decode(data, &c) != nil || c.At <= 0 || c.ID == "" {
			return invalid
		}
		jid, err := types.ParseJID(q.Chat)
		if err != nil {
			return invalid
		}
		info := &types.MessageInfo{ID: c.ID, Timestamp: time.Unix(c.At, 0), MessageSource: types.MessageSource{Chat: jid, IsFromMe: c.Own}}
		ctx, cancel := context.WithTimeout(s.ctx, 5*time.Second)
		defer cancel()
		_, err = b.client.SendPeerMessage(ctx, b.client.BuildHistorySyncRequest(info, 50))
		return b.write(map[string]any{"kind": "idle", "gap": err != nil})
	}
	return invalid
}
