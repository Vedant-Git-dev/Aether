package main

import (
	"context"
	"encoding/json"
	"regexp"
	"time"

	"go.mau.fi/whatsmeow/types"
)

var phoneJID = regexp.MustCompile(`^[1-9][0-9]{6,14}@s\.whatsapp\.net$`)
var lidJID = regexp.MustCompile(`^[1-9][0-9]{0,19}@lid$`)
var groupJID = regexp.MustCompile(`^[0-9-]{1,40}@g\.us$`)

type scope struct {
	Kind, Account, Mode, Owner string
	Filtering                  *bool
	Direct, Groups             []string
}

func (b *bridge) apply(f frame) error {
	var s scope
	if b.client == nil || decode(f.Payload, &s) != nil || s.Account != b.account || s.Mode != b.mode || !phoneJID.MatchString(s.Owner) || (s.Owner == b.account) != (b.mode == "personal") ||
		s.Filtering == nil || (s.Mode == "dedicated" && *s.Filtering) || s.Direct == nil || s.Groups == nil ||
		f.Generation != b.current.Generation || *f.Permission <= *b.current.Permission || f.ID <= b.current.ID {
		return invalid
	}
	for _, id := range s.Direct {
		if !phoneJID.MatchString(id) && !lidJID.MatchString(id) {
			return invalid
		}
	}
	for _, id := range s.Groups {
		if !groupJID.MatchString(id) {
			return invalid
		}
	}
	b.current = f.header
	b.scope = &s
	if liveAccess {
		b.openStream()
	}
	return b.status("disconnected", "")
}

func (b *bridge) allows(h header, account, kind, chat string) bool {
	if b.scope == nil || !b.matches(h) || account != b.account || chat == account {
		return false
	}
	var allowed []string
	switch kind {
	case "group":
		allowed = b.scope.Groups
	case "direct":
		if !*b.scope.Filtering && phoneJID.MatchString(chat) {
			return true
		}
		allowed = b.scope.Direct
	default:
		return false
	}
	for _, jid := range allowed {
		if jid == chat {
			return true
		}
	}
	return false
}

func (b *bridge) lookup(data json.RawMessage) error {
	var query struct {
		Kind, Account    string
		Numbers, Handles []string
		Groups           bool
	}
	if b.client == nil || !b.client.IsLoggedIn() || decode(data, &query) != nil || query.Account != b.account || len(query.Numbers) > 2048 || len(query.Handles) > 256 {
		return invalid
	}
	ctx, cancel := context.WithTimeout(context.Background(), 7*time.Second)
	defer cancel()
	groups := []map[string]string{}
	aliases := map[string][]string{}
	handles := []string{}
	if len(query.Handles) > 0 {
		ids := make([]types.JID, 0, len(query.Handles))
		requested := map[string]bool{}
		for _, h := range query.Handles {
			jid, err := types.ParseJID(h)
			if err != nil || !lidJID.MatchString(h) || jid == b.client.Store.GetLID().ToNonAD() {
				return invalid
			}
			requested[h] = true
			ids = append(ids, jid)
		}
		devices, err := b.client.GetUserDevices(ctx, ids)
		if err != nil {
			return invalid
		}
		for _, d := range devices {
			h := d.ToNonAD().String()
			if requested[h] {
				handles = append(handles, h)
				delete(requested, h)
			}
		}
	}
	if query.Groups {
		joined, err := b.client.GetJoinedGroups(ctx)
		if err != nil {
			return invalid
		}
		for _, g := range joined {
			if g.JID.Server == types.GroupServer {
				groups = append(groups, map[string]string{"jid": g.JID.String(), "name": g.Name})
			}
		}
	}
	if len(query.Numbers) > 0 {
		aliasesFound, err := b.client.IsOnWhatsApp(ctx, query.Numbers)
		if err != nil {
			return invalid
		}
		for _, peer := range aliasesFound {
			if !peer.IsIn {
				continue
			}
			pn := peer.PhoneNumber
			if peer.JID.Server == types.DefaultUserServer {
				pn = peer.JID
			}
			if !phoneJID.MatchString(pn.String()) {
				continue
			}
			key := "+" + pn.User
			if _, exists := aliases[key]; exists {
				return invalid
			}
			aliases[key] = []string{pn.String()}
			if peer.JID.Server == types.HiddenUserServer {
				aliases[key] = append(aliases[key], peer.JID.String())
			}
		}
	}
	return b.write(map[string]any{"kind": "directory", "account": b.account, "groups": groups, "aliases": aliases, "handles": handles})
}
