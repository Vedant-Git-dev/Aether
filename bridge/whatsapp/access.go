package main

import (
	"context"
	"encoding/json"
	"regexp"
	"strings"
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
	b.openStream()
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
		Groups, Contacts bool
	}
	if b.client == nil || !b.client.IsLoggedIn() || decode(data, &query) != nil || query.Account != b.account || len(query.Numbers) > 2048 || len(query.Handles) > 256 {
		return invalid
	}
	ctx, cancel := context.WithTimeout(context.Background(), 7*time.Second)
	defer cancel()
	groups := []map[string]any{}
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
	if query.Contacts {
		if b.mode != "personal" || b.session == nil || query.Groups || len(query.Numbers)+len(query.Handles) != 0 {
			return invalid
		}
		b.syncContacts()
		names := b.session.contactNames(b.account, b.client.Store.GetLID().ToNonAD().String())
		return b.write(map[string]any{"kind": "directory", "account": b.account, "groups": groups, "aliases": aliases, "contacts": names})
	}
	if query.Groups {
		joined, err := b.client.GetJoinedGroups(ctx)
		if err != nil {
			return invalid
		}
		for _, g := range joined {
			if g.JID.Server == types.GroupServer {
				groups = append(groups, map[string]any{"jid": g.JID.String(), "name": g.Name, "members": max(g.ParticipantCount, len(g.Participants))})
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

func (s *pendingStore) contactNames(account, ownLID string) map[string]string {
	s.mu.Lock()
	defer s.mu.Unlock()
	names := make(map[string]string, len(s.keys.Contacts))
	for id, name := range s.keys.Contacts {
		if id != account && id != ownLID {
			names[id] = name
		}
	}
	for pn, lid := range s.keys.LIDs {
		alias := lid + "@lid"
		if name, ok := names[alias]; ok {
			delete(names, alias)
			id := pn + "@s.whatsapp.net"
			if id != account && names[id] == "" {
				names[id] = name
			}
		}
	}
	return names
}

func (s *pendingStore) rememberContact(jid, name, fallback string, saved bool) {
	if name == "" {
		name = fallback
	}
	if name == "" || (!phoneJID.MatchString(jid) && !lidJID.MatchString(jid)) {
		return
	}
	if len(name) > 384 {
		return
	}
	name = strings.TrimSpace(strings.Map(func(r rune) rune {
		if r < ' ' || r == '<' || r == '>' || r == '&' || r >= 0x2028 && r <= 0x202e || r >= 0x2066 && r <= 0x2069 {
			return -1
		}
		return r
	}, name))
	if name == "" || len(name) > 96 {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	old := s.keys.Contacts[jid]
	if old == name || old != "" && !saved || old == "" && len(s.keys.Contacts) >= 2048 {
		return
	}
	if s.keys.Contacts == nil {
		s.keys.Contacts = map[string]string{}
	}
	s.keys.Contacts[jid] = strings.Clone(name)
	s.dirty = true
}
