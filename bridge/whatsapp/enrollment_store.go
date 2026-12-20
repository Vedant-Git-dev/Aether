// Only protocol keys required for the private challenge are retained during
// enrollment. Nothing is written to disk or committed before ownership proof.
package main

import (
	"context"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/util/keys"
)

type enrollmentKeys struct {
	Identities     map[string][32]byte
	Sessions       map[string][]byte
	PreKeys        map[uint32][32]byte
	Last, Uploaded uint32
}

type pendingStore struct {
	*store.NoopStore
	mu     sync.Mutex
	keys   enrollmentKeys
	device *deviceRecord
	dirty  bool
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
	if old, ok := s.keys.Identities[id]; (ok && old != key) || len(s.keys.Identities) >= 128 {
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

func (s *pendingStore) PutSession(_ context.Context, id string, data []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.keys.Sessions) >= 64 || len(data) > 16384 {
		return invalid
	}
	s.dirty = true
	s.keys.Sessions[id] = data
	return nil
}

func (s *pendingStore) GetOrGenPreKeys(_ context.Context, count uint32) ([]*keys.PreKey, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if count > 256 || s.keys.Last+count > 512 {
		return nil, invalid
	}
	result := make([]*keys.PreKey, count)
	for i := range result {
		s.dirty = true
		s.keys.Last++
		key := keys.NewPreKey(s.keys.Last)
		result[i] = key
		s.keys.PreKeys[key.KeyID] = *key.Priv
	}
	return result, nil
}

func (s *pendingStore) GenOnePreKey(ctx context.Context) (*keys.PreKey, error) {
	list, err := s.GetOrGenPreKeys(ctx, 1)
	if err != nil {
		return nil, err
	}
	return list[0], nil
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

func (s *pendingStore) GetPNForLID(_ context.Context, _ types.JID) (types.JID, error) {
	return types.EmptyJID, nil
}

func (s *pendingStore) GetLIDForPN(_ context.Context, _ types.JID) (types.JID, error) {
	return types.EmptyJID, nil
}

func (b *bridge) connect() error {
	d := b.client.Store
	ps := pending()
	record := deviceData(d)
	ps.device = &record
	ps.keys = *b.bootstrap
	if ps.keys.Identities == nil || ps.keys.PreKeys == nil || ps.keys.Sessions == nil {
		return invalid
	}
	d.Container = ps
	d.SetAllStores(ps)
	d.LIDs = ps
	b.session = ps
	if err := b.client.Connect(); err != nil {
		return err
	}
	if !b.client.WaitForConnection(6*time.Second) || d.GetJID().ToNonAD().String() != b.account {
		b.client.Disconnect()
		return invalid
	}
	return nil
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
