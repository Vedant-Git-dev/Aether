package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"time"

	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/store"
)

// Only the personal contact collection is readable. Keep the incremental
// snapshot in memory and restore its keys with the encrypted device.
const contactCollection = string(appstate.WAPatchCriticalUnblockLow)

type contactState struct {
	version uint64
	hash    [128]byte
	macs    map[string][]byte
}

func (s *pendingStore) PutAppStateSyncKey(_ context.Context, id []byte, key store.AppStateSyncKey) error {
	if !s.personal || len(id) == 0 || len(id) > 64 || len(key.Data) != 32 || len(key.Fingerprint) > 512 {
		return invalid
	}
	ref := base64.RawStdEncoding.EncodeToString(id)
	s.mu.Lock()
	defer s.mu.Unlock()
	if old, ok := s.keys.ContactKeys[ref]; ok {
		if !bytes.Equal(old.Data, key.Data) {
			return invalid
		}
		return nil
	}
	if len(s.keys.ContactKeys) >= 128 {
		return invalid
	}
	if s.keys.ContactKeys == nil {
		s.keys.ContactKeys = make(map[string]store.AppStateSyncKey)
	}
	key.Data, key.Fingerprint = bytes.Clone(key.Data), bytes.Clone(key.Fingerprint)
	s.keys.ContactKeys[ref] = key
	s.dirty = true
	return nil
}

func (s *pendingStore) GetAppStateSyncKey(_ context.Context, id []byte) (*store.AppStateSyncKey, error) {
	if !s.personal {
		return nil, invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	key, ok := s.keys.ContactKeys[base64.RawStdEncoding.EncodeToString(id)]
	if !ok {
		return nil, nil
	}
	return &key, nil
}

func (s *pendingStore) GetAppStateVersion(_ context.Context, name string) (uint64, [128]byte, error) {
	if !s.personal || name != contactCollection || s.pairing {
		return 0, [128]byte{}, invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.contacts.version, s.contacts.hash, nil
}

func (s *pendingStore) DeleteAppStateVersion(_ context.Context, name string) error {
	if !s.personal || name != contactCollection {
		return invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.contacts = contactState{}
	return nil
}

func (s *pendingStore) PutAppStateVersion(_ context.Context, name string, version uint64, hash [128]byte) error {
	if !s.personal || name != contactCollection {
		return invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.contacts.version, s.contacts.hash = version, hash
	return nil
}

func (s *pendingStore) GetAppStateMutationMAC(_ context.Context, name string, index []byte) ([]byte, error) {
	if !s.personal || name != contactCollection {
		return nil, invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.contacts.macs[string(index)], nil
}

func (s *pendingStore) DeleteAppStateMutationMACs(_ context.Context, name string, indices [][]byte) error {
	if !s.personal || name != contactCollection {
		return invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, i := range indices {
		delete(s.contacts.macs, string(i))
	}
	return nil
}

func (s *pendingStore) PutAppStateMutationMACs(_ context.Context, name string, version uint64, changes []store.AppStateMutationMAC) error {
	if !s.personal || name != contactCollection {
		return invalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.contacts.macs == nil {
		s.contacts.macs = make(map[string][]byte)
	}
	for _, m := range changes {
		if len(m.IndexMAC) != 32 || len(m.ValueMAC) != 32 || (len(s.contacts.macs) >= 8192 && s.contacts.macs[string(m.IndexMAC)] == nil) {
			s.contacts = contactState{}
			return invalid
		}
		s.contacts.macs[string(m.IndexMAC)] = bytes.Clone(m.ValueMAC)
	}
	return nil
}

func (b *bridge) syncContacts() {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	_ = b.client.FetchAppState(ctx, appstate.WAPatchCriticalUnblockLow, false, true)
}
