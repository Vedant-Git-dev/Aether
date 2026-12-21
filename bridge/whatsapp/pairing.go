package main

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/binary"
	"encoding/json"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"go.mau.fi/whatsmeow/util/keys"
	waLog "go.mau.fi/whatsmeow/util/log"
)

type enrollment struct {
	mu                 sync.Mutex
	owner, alias, code string
	issued             time.Time
	failures           int
	proved             bool
	messageID          string
}

func (e *enrollment) receive(event any) {
	msg, ok := event.(*events.Message)
	if !ok || msg.SourceWebMsg != nil || msg.RetryCount != 0 || msg.UnavailableRequestID != "" || msg.IsEdit || msg.IsBotForwarded || msg.IsEphemeral || msg.IsViewOnce {
		return
	}
	info := msg.Info
	if info.IsGroup || info.Multicast || info.Edit != "" || info.ID == "" {
		return
	}
	body := msg.Message.GetConversation()
	if ext := msg.Message.GetExtendedTextMessage(); ext != nil {
		ctx := ext.GetContextInfo()
		if ctx.GetIsForwarded() || ctx.GetForwardingScore() != 0 || ctx.GetQuotedMessage() != nil || ctx.GetStanzaID() != "" {
			return
		}
		body = ext.GetText()
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.code == "" || e.proved || e.failures >= 5 || info.Timestamp.Unix() < e.issued.Unix() || info.Timestamp.After(time.Now().Add(5*time.Second)) {
		return
	}
	matches := func(id string) bool { return id == e.owner || e.alias != "" && id == e.alias }
	if !matches(info.Sender.ToNonAD().String()) || !matches(info.Chat.ToNonAD().String()) {
		return
	}
	if info.IsFromMe {
		return
	}
	if subtle.ConstantTimeCompare([]byte(body), []byte(e.code)) != 1 {
		e.failures++
		return
	}
	e.proved = true
	e.messageID = info.ID
}

type pairCommand struct{ Kind, Mode, Owner, Code string }

func (cmd pairCommand) validStep(scanned bool) bool {
	switch cmd.Kind {
	case "observe":
		return cmd.Code == ""
	case "confirm":
		return scanned && cmd.Mode == "personal" && cmd.Code == ""
	case "challenge":
		return scanned && cmd.Mode == "dedicated" && len(cmd.Code) == 16
	case "check":
		return scanned && cmd.Mode == "dedicated" && cmd.Code == ""
	}
	return false
}

func (b *bridge) pair(first frame) error {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	ps := pending()
	var registration [4]byte
	rand.Read(registration[:])
	secret := make([]byte, 32)
	rand.Read(secret)
	d := &store.Device{Log: waLog.Noop, Container: ps, LIDs: ps, NoiseKey: keys.NewKeyPair(), IdentityKey: keys.NewKeyPair(), RegistrationID: binary.BigEndian.Uint32(registration[:]), AdvSecretKey: secret}
	d.SignedPreKey = d.IdentityKey.CreateSignedPreKey(1)
	d.SetAllStores(ps)
	client := whatsmeow.NewClient(d, waLog.Noop)
	client.ManualHistorySyncDownload = true
	client.DisableManualHistorySyncReceipt = true
	client.AutoTrustIdentity = false
	client.EnableAutoReconnect = false
	client.SynchronousAck = true
	defer client.Disconnect()
	var cmd pairCommand
	if decode(first.Payload, &cmd) != nil || cmd.Kind != "begin" || (cmd.Mode != "personal" && cmd.Mode != "dedicated") || cmd.Code != "" || *first.Permission != 0 {
		return invalid
	}
	mode, tel := cmd.Mode, cmd.Owner
	ps.personal, ps.pairing = mode == "personal", true
	if (mode == "personal" && tel != "") || (mode == "dedicated" && (len(tel) < 2 || tel[0] != '+' || !phoneJID.MatchString(tel[1:]+"@s.whatsapp.net"))) {
		return invalid
	}
	e := &enrollment{}
	connected := make(chan struct{}, 1)
	client.AddEventHandler(func(event any) {
		if _, ok := event.(*events.Connected); ok {
			select {
			case connected <- struct{}{}:
			default:
			}
		}
		if mode == "dedicated" {
			e.receive(event)
		}
	})
	qr, err := client.GetQRChannel(ctx)
	if err != nil || client.ConnectContext(ctx) != nil {
		return invalid
	}
	var code, account, owner, alias string
	f := first
	for {
		b.current = f.header
		update := map[string]any{"kind": "pair_update"}
		if account == "" {
			var next whatsmeow.QRChannelItem
			if code == "" {
				select {
				case next = <-qr:
				case <-ctx.Done():
					return invalid
				}
			} else {
				select {
				case next = <-qr:
				default:
					next = whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: code}
				}
			}
			switch next.Event {
			case whatsmeow.QRChannelEventCode:
				code = next.Code
				update["qr"] = code
			case whatsmeow.QRChannelSuccess.Event:
				select {
				case <-connected:
					if !client.IsLoggedIn() {
						return invalid
					}
				case <-time.After(6 * time.Second):
					return invalid
				case <-ctx.Done():
					return invalid
				}
				account = d.GetJID().ToNonAD().String()
				owner = account
				alias = d.GetLID().ToNonAD().String()
				if mode == "dedicated" {
					peers, err := client.IsOnWhatsApp(ctx, []string{tel})
					if err != nil || len(peers) != 1 || !peers[0].IsIn {
						return invalid
					}
					peer := peers[0]
					owner = peer.JID.String()
					alias = ""
					if peer.JID.Server == types.HiddenUserServer {
						owner = peer.PhoneNumber.String()
						alias = peer.JID.String()
					}
					if owner == account || !phoneJID.MatchString(owner) || "+"+owner[:len(owner)-len("@s.whatsapp.net")] != tel {
						return invalid
					}
				}
			default:
				return invalid
			}
		}
		if account != "" {
			update["account"] = account
			update["owner"] = owner
			e.mu.Lock()
			if cmd.Kind == "challenge" && e.code == "" {
				e.owner, e.alias, e.code, e.issued = owner, alias, cmd.Code, time.Now()
			}
			proved, failed, challenge := e.proved, e.failures >= 5, e.code
			e.mu.Unlock()
			if failed {
				return invalid
			}
			if proved && cmd.Kind == "check" {
				update["proof"] = map[string]any{"message_id": e.messageID, "chat": owner, "author": owner, "device": "external", "code": challenge, "fresh": true, "edited": false, "forwarded": false}
			}
			if cmd.Kind == "confirm" || update["proof"] != nil {
				client.Disconnect()
				ps.mu.Lock()
				defer ps.mu.Unlock()
				if ps.device == nil {
					return invalid
				}
				ps.device.Enrollment = &ps.keys
				raw, err := json.Marshal(ps.device)
				if err != nil || len(raw) > 384<<10 {
					return invalid
				}
				update["device"] = string(raw)
				return b.write(update)
			}
		}
		if b.write(update) != nil {
			return invalid
		}
		f, err = readFrame(b.in)
		cmd = pairCommand{}
		if err != nil || ctx.Err() != nil || !b.matches(f.header) || f.ID <= b.current.ID || decode(f.Payload, &cmd) != nil || cmd.Mode != mode || cmd.Owner != tel ||
			!cmd.validStep(account != "") {
			return invalid
		}
	}
}
