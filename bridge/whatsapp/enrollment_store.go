// Only protocol keys required for the private challenge are retained during
// enrollment. Nothing is written to disk or committed before ownership proof.
package main

import (
	"context"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/util/keys"
)

type enrollmentKeys struct {
	ContactKeys    map[string]store.AppStateSyncKey `json:",omitempty"`
	Contacts       map[string]string                `json:",omitempty"`
	Identities     map[string][32]byte
	Sessions       map[string][]byte
	Senders        map[string][]byte `json:",omitempty"`
	LIDs           map[string]string `json:",omitempty"`
	PreKeys        map[uint32][32]byte
	Last, Uploaded uint32
}

type pendingStore struct {
	*store.NoopStore
	mu              sync.Mutex
	keys            enrollmentKeys
	device          *deviceRecord
	dirty           bool
	personal        bool
	pairing         bool
	contacts        contactState
	nextContactSync time.Time
}

func pending() *pendingStore {
	return &pendingStore{NoopStore: &store.NoopStore{Error: invalid}, keys: enrollmentKeys{Identities: make(map[string][32]byte), Sessions: make(map[string][]byte), PreKeys: make(map[uint32][32]byte)}}
}

func (s *pendingStore) PutDevice(_ context.Context, d *store.Device) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	record := deviceData(d)
	if !record.valid() {
		return invalid
	}
	s.dirty = true
	s.device = &record
	return nil
}

func (s *pendingStore) DeleteDevice(_ context.Context, d *store.Device) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.dirty = true
	s.device = nil
	return nil
}

func (s *pendingStore) PutIdentity(_ context.Context, id string, key [32]byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if old, ok := s.keys.Identities[id]; (ok && old != key) || (!ok && len(s.keys.Identities) >= 128) {
		return invalid
	}
	s.dirty = true
	s.keys.Identities[id] = key
	return nil
}

func (s *pendingStore) IsTrustedIdentity(_ context.Context, id string, key [32]byte) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	old, ok := s.keys.Identities[id]
	return !ok || key == old, nil
}

func (s *pendingStore) GetSession(_ context.Context, id string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.keys.Sessions[id], nil
}

func (s *pendingStore) HasSession(ctx context.Context, id string) (bool, error) {
	sess, _ := s.GetSession(ctx, id)
	return sess != nil, nil
}

func (s *pendingStore) PutSession(ctx context.Context, id string, data []byte) error {
	return s.PutManySessions(ctx, map[string][]byte{id: data})
}

func (s *pendingStore) GetManySessions(_ context.Context, ids []string) (map[string][]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	result := make(map[string][]byte, len(ids))
	for _, id := range ids {
		result[id] = s.keys.Sessions[id]
	}
	return result, nil
}

func (s *pendingStore) PutManySessions(_ context.Context, sessions map[string][]byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	count := len(s.keys.Sessions)
	for id, data := range sessions {
		if _, ok := s.keys.Sessions[id]; !ok {
			count++
		}
		if count > 128 || len(data) > 16384 {
			return invalid
		}
	}
	for id, data := range sessions {
		s.keys.Sessions[id] = data
		s.dirty = true
	}
	return nil
}

func (s *pendingStore) PutSenderKey(_ context.Context, group, user string, data []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.keys.Senders == nil {
		s.keys.Senders = make(map[string][]byte)
	}
	id := group + "@" + user
	if _, ok := s.keys.Senders[id]; (!ok && len(s.keys.Senders) >= 256) || len(data) > 16384 {
		return invalid
	}
	s.keys.Senders[id] = data
	s.dirty = true
	return nil
}

func (s *pendingStore) GetSenderKey(_ context.Context, group, user string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.keys.Senders[group+"@"+user], nil
}

func (s *pendingStore) MigratePNToLID(_ context.Context, pn, lid types.JID) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if lid.User == "" || s.keys.LIDs[pn.User] != lid.User || pn.Server != types.DefaultUserServer || lid.Server != types.HiddenUserServer {
		return invalid
	}
	from, to := pn.SignalAddressUser()+":", lid.SignalAddressUser()+":"
	for id, identity := range s.keys.Identities {
		if suffix, ok := strings.CutPrefix(id, from); ok {
			if other, exists := s.keys.Identities[to+suffix]; exists && other != identity {
				return invalid
			}
		}
	}
	s.dirty = migrate(s.keys.Sessions, from, to) || s.dirty
	s.dirty = migrate(s.keys.Identities, from, to) || s.dirty
	s.dirty = migrate(s.keys.Senders, "@"+from, "@"+to) || s.dirty
	return nil
}

func migrate[T any](items map[string]T, from, to string) bool {
	changed := false
	for id, val := range items {
		if !strings.HasPrefix(id, from) && !(strings.HasPrefix(from, "@") && strings.Contains(id, from)) {
			continue
		}
		next := strings.Replace(id, from, to, 1)
		if _, ok := items[next]; !ok {
			items[next] = val
		}
		delete(items, id)
		changed = true
	}
	return changed
}

func (s *pendingStore) GetOrGenPreKeys(_ context.Context, count uint32) ([]*keys.PreKey, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if count > 1024 || s.keys.Last >= 1<<24-count {
		return nil, invalid
	}
	result := make([]*keys.PreKey, 0, count)
	for id := s.keys.Uploaded + 1; id <= s.keys.Last && uint32(len(result)) < count; id++ {
		if priv, ok := s.keys.PreKeys[id]; ok {
			result = append(result, &keys.PreKey{KeyPair: *keys.NewKeyPairFromPrivateKey(priv), KeyID: id})
		}
	}
	if len(s.keys.PreKeys)+int(count)-len(result) > 1024 {
		return nil, invalid
	}
	for uint32(len(result)) < count {
		s.dirty = true
		s.keys.Last++
		key := keys.NewPreKey(s.keys.Last)
		result = append(result, key)
		s.keys.PreKeys[key.KeyID] = *key.Priv
	}
	return result, nil
}

func (s *pendingStore) GenOnePreKey(_ context.Context) (*keys.PreKey, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.keys.PreKeys) >= 1024 || s.keys.Last >= 1<<24-1 {
		return nil, invalid
	}
	s.keys.Last++
	key := keys.NewPreKey(s.keys.Last)
	s.keys.PreKeys[key.KeyID] = *key.Priv
	s.dirty = true
	return key, nil
}

func (s *pendingStore) GetPreKey(_ context.Context, id uint32) (*keys.PreKey, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	priv, ok := s.keys.PreKeys[id]
	if !ok {
		return nil, nil
	}
	return &keys.PreKey{KeyPair: *keys.NewKeyPairFromPrivateKey(priv), KeyID: id}, nil
}

func (s *pendingStore) RemovePreKey(_ context.Context, id uint32) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.dirty = true
	delete(s.keys.PreKeys, id)
	return nil
}

func (s *pendingStore) MarkPreKeysAsUploaded(_ context.Context, id uint32) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.dirty = true
	if id > s.keys.Last || id < s.keys.Uploaded {
		return invalid
	}
	s.keys.Uploaded = id
	return nil
}

func (s *pendingStore) UploadedPreKeyCount(_ context.Context) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	count := 0
	for id := range s.keys.PreKeys {
		if id <= s.keys.Uploaded {
			count++
		}
	}
	return count, nil
}

func (s *pendingStore) PutLIDMapping(ctx context.Context, lid, pn types.JID) error {
	return s.PutManyLIDMappings(ctx, []store.LIDMapping{{LID: lid, PN: pn}})
}

func (s *pendingStore) PutManyLIDMappings(_ context.Context, mappings []store.LIDMapping) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.keys.LIDs == nil {
		s.keys.LIDs = make(map[string]string)
	}
	for _, m := range mappings {
		if !phoneJID.MatchString(m.PN.ToNonAD().String()) || !lidJID.MatchString(m.LID.ToNonAD().String()) {
			return invalid
		}
		if s.keys.LIDs[m.PN.User] == m.LID.User {
			continue
		}
		if len(s.keys.LIDs) >= 2048 && s.keys.LIDs[m.PN.User] == "" {
			return invalid
		}
		for pn, lid := range s.keys.LIDs {
			if lid == m.LID.User {
				delete(s.keys.LIDs, pn)
			}
		}
		s.keys.LIDs[m.PN.User] = m.LID.User
		s.dirty = true
	}
	return nil
}

func (s *pendingStore) GetPNForLID(_ context.Context, lid types.JID) (types.JID, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for pn, user := range s.keys.LIDs {
		if lid.Server == types.HiddenUserServer && user == lid.User {
			return types.JID{User: pn, Server: types.DefaultUserServer, Device: lid.Device}, nil
		}
	}
	return types.EmptyJID, nil
}

func (s *pendingStore) GetLIDForPN(ctx context.Context, pn types.JID) (types.JID, error) {
	result, err := s.GetManyLIDsForPNs(ctx, []types.JID{pn})
	return result[pn], err
}

func (s *pendingStore) GetManyLIDsForPNs(_ context.Context, pns []types.JID) (map[types.JID]types.JID, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	result := make(map[types.JID]types.JID)
	for _, pn := range pns {
		if user := s.keys.LIDs[pn.User]; pn.Server == types.DefaultUserServer && user != "" {
			result[pn] = types.JID{User: user, Server: types.HiddenUserServer, Device: pn.Device}
		}
	}
	return result, nil
}

func (b *bridge) connect() error {
	d := b.client.Store
	ps := pending()
	record := deviceData(d)
	ps.device = &record
	ps.keys = *b.bootstrap
	ps.personal = b.mode == "personal"
	if ps.keys.Identities == nil || ps.keys.PreKeys == nil || ps.keys.Sessions == nil {
		return invalid
	}
	d.Container = ps
	d.SetAllStores(ps)
	d.LIDs = ps
	b.session = ps
	if ps.personal {
		b.client.EmitAppStateEventsOnFullSync = true
		b.client.AddEventHandler(ps.contactEvent)
	}
	b.client.SynchronousAck = true
	if err := b.client.Connect(); err != nil {
		return err
	}
	if !b.client.WaitForConnection(6*time.Second) || ps.revoked() || d.GetJID().ToNonAD().String() != b.account {
		b.client.Disconnect()
		return invalid
	}
	b.syncContacts()
	return nil
}

func (s *pendingStore) revoked() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.device == nil
}

func (b *bridge) flush() error {
	s := b.session
	if s == nil {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.device == nil {
		_ = b.status("needs_pairing", "revoked")
		return invalid
	}
	if !s.dirty {
		return nil
	}
	record := *s.device
	record.Enrollment = &s.keys
	if err := b.saveDevice(record); err != nil {
		return err
	}
	s.dirty = false
	return nil
}

func (s *pendingStore) PutContactName(ctx context.Context, jid types.JID, first, full string) error {
	if !s.personal {
		return nil
	}
	if jid.Server == types.HiddenUserServer {
		if pn, _ := s.GetPNForLID(ctx, jid); !pn.IsEmpty() {
			jid = pn
		}
	}
	id := jid.ToNonAD().String()
	if first == "" && full == "" {
		s.mu.Lock()
		before := len(s.keys.Contacts)
		delete(s.keys.Contacts, id)
		if jid.Server == types.DefaultUserServer {
			if lid := s.keys.LIDs[jid.User]; lid != "" {
				delete(s.keys.Contacts, lid+"@lid")
			}
		}
		s.dirty = s.dirty || len(s.keys.Contacts) != before
		s.mu.Unlock()
	} else {
		s.rememberContact(id, full, first, true)
	}
	return nil
}

func (s *pendingStore) PutAllContactNames(ctx context.Context, entries []store.ContactEntry) error {
	if !s.personal {
		return nil
	}
	for _, e := range entries {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := s.PutContactName(ctx, e.JID, e.FirstName, e.FullName); err != nil {
			return err
		}
	}
	return nil
}
