package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"

	"go.mau.fi/libsignal/ecc"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/util/keys"
	waLog "go.mau.fi/whatsmeow/util/log"
)

const chunkSize = 240 << 10
const indexPrefix = "snapshot:"
const maxParts = 28

type snapshotIndex struct {
	Bank  int
	Count int
}

func partRef(bank, index int) string {
	return fmt.Sprintf("snapshot-%d-%d", bank, index)
}

type deviceRecord struct {
	Enrollment                                           *enrollmentKeys `json:",omitempty"`
	ID, LID                                              string
	Noise, Identity, PreKey, Signature, Secret           []byte
	Registration, KeyID                                  uint32
	Account                                              *waAdv.ADVSignedDeviceIdentity
	Platform, BusinessName, PushName, CompanionMetaNonce string
	LIDMigrationTimestamp                                int64
}

func (r *deviceRecord) valid() bool {
	return len(r.Noise) == 32 && len(r.Identity) == 32 && len(r.PreKey) == 32 &&
		len(r.Secret) == 32 && len(r.Signature) == 64 && r.Account != nil &&
		len(r.Account.Details) > 0 && len(r.Account.AccountSignatureKey) == 32 &&
		len(r.Account.AccountSignature) == 64 && len(r.Account.DeviceSignature) == 64
}

func (b *bridge) records(request map[string]any, expected int64) (string, error) {
	request["revision"] = b.revision
	if err := b.write(request); err != nil {
		return "", err
	}
	f, err := readFrame(b.in)
	if err != nil || f.ID != b.current.ID || !b.matches(f.header) {
		return "", invalid
	}
	var response struct {
		Kind     string `json:"kind"`
		Revision *int64 `json:"revision"`
		Value    string `json:"value"`
	}
	if decode(f.Payload, &response) != nil || response.Kind != "records" || response.Revision == nil || *response.Revision != expected {
		return "", invalid
	}
	b.revision = expected
	return response.Value, nil
}

func (b *bridge) restore() error {
	value, err := b.records(map[string]any{"kind": "load", "key": map[string]string{"namespace": "device", "ref": "current"}}, b.revision)
	if err != nil {
		return err
	}
	if strings.HasPrefix(value, indexPrefix) {
		var index snapshotIndex
		if decode([]byte(value[len(indexPrefix):]), &index) != nil || index.Bank < 0 || index.Bank > 1 || index.Count < 2 || index.Count > maxParts {
			return invalid
		}
		var joined strings.Builder
		joined.Grow(index.Count * chunkSize)
		for i := 0; i < index.Count; i++ {
			part, err := b.records(map[string]any{"kind": "load", "key": map[string]string{"namespace": "session", "ref": partRef(index.Bank, i)}}, b.revision)
			if err != nil || len(part) > base64.StdEncoding.EncodedLen(chunkSize) {
				return invalid
			}
			raw, err := base64.StdEncoding.DecodeString(part)
			if err != nil || len(raw) == 0 || len(raw) > chunkSize || (i < index.Count-1 && len(raw) != chunkSize) {
				return invalid
			}
			joined.Write(raw)
		}
		value = joined.String()
		b.bank = index.Bank
	}
	var r deviceRecord
	if decode([]byte(value), &r) != nil || !r.valid() {
		return invalid
	}
	id, err := types.ParseJID(r.ID)
	if err != nil || id.String() != r.ID || id.Server != types.DefaultUserServer || id.Device == 0 || id.User == "" || id.ToNonAD().String() != b.account {
		return invalid
	}
	lid, err := types.ParseJID(r.LID)
	if err != nil || lid.String() != r.LID || (r.LID != "" && (lid.User == "" || lid.Server != types.HiddenUserServer)) {
		return invalid
	}
	identity := keys.NewKeyPairFromPrivateKey([32]byte(r.Identity))
	pre := &keys.PreKey{
		KeyPair:   *keys.NewKeyPairFromPrivateKey([32]byte(r.PreKey)),
		KeyID:     r.KeyID,
		Signature: (*[64]byte)(r.Signature),
	}
	if !ecc.VerifySignature(ecc.NewDjbECPublicKey(*identity.Pub), ecc.NewDjbECPublicKey(*pre.Pub).Serialize(), *pre.Signature) {
		return invalid
	}
	d := &store.Device{
		ID:                    &id,
		LID:                   lid,
		Container:             b,
		Log:                   waLog.Noop,
		IdentityKey:           identity,
		NoiseKey:              keys.NewKeyPairFromPrivateKey([32]byte(r.Noise)),
		SignedPreKey:          pre,
		RegistrationID:        r.Registration,
		AdvSecretKey:          r.Secret,
		Account:               r.Account,
		Platform:              r.Platform,
		BusinessName:          r.BusinessName,
		PushName:              r.PushName,
		LIDMigrationTimestamp: r.LIDMigrationTimestamp,
		CompanionMetaNonce:    r.CompanionMetaNonce,
	}
	b.bootstrap = r.Enrollment
	b.client = whatsmeow.NewClient(d, waLog.Noop)
	b.client.EnableAutoReconnect = false
	b.client.AutoTrustIdentity = false
	b.client.ManualHistorySyncDownload = true
	return nil
}

func (b *bridge) PutDevice(ctx context.Context, d *store.Device) error {
	if ctx.Err() != nil || b.client == nil || d != b.client.Store || d.GetJID().ToNonAD().String() != b.account {
		return invalid
	}
	record := deviceData(d)
	if b.bootstrap != nil {
		record.Enrollment = b.bootstrap
	}
	return b.saveDevice(record)
}

func deviceData(d *store.Device) deviceRecord {
	return deviceRecord{
		ID:                    d.GetJID().String(),
		LID:                   d.LID.String(),
		Noise:                 d.NoiseKey.Priv[:],
		Identity:              d.IdentityKey.Priv[:],
		PreKey:                d.SignedPreKey.Priv[:],
		Signature:             d.SignedPreKey.Signature[:],
		Secret:                d.AdvSecretKey,
		Registration:          d.RegistrationID,
		KeyID:                 d.SignedPreKey.KeyID,
		Account:               d.Account,
		Platform:              d.Platform,
		BusinessName:          d.BusinessName,
		PushName:              d.PushName,
		LIDMigrationTimestamp: d.LIDMigrationTimestamp,
		CompanionMetaNonce:    d.CompanionMetaNonce,
	}
}
func (b *bridge) saveDevice(record deviceRecord) error {
	if !record.valid() {
		return invalid
	}
	data, err := json.Marshal(record)
	if err != nil {
		return invalid
	}
	save := func(namespace, ref, value string) error {
		_, err := b.records(map[string]any{"kind": "save", "changes": []map[string]string{{"namespace": namespace, "ref": ref, "value": value}}}, b.revision+1)
		return err
	}
	if len(data) <= chunkSize {
		return save("device", "current", string(data))
	}

	// Write the inactive bank first. Only the final device write publishes it.
	index := snapshotIndex{Bank: 1 - b.bank, Count: (len(data) + chunkSize - 1) / chunkSize}
	if index.Count > maxParts {
		return invalid
	}
	for i := 0; i < index.Count; i++ {
		part := data[i*chunkSize : min(len(data), (i+1)*chunkSize)]
		if err = save("session", partRef(index.Bank, i), base64.StdEncoding.EncodeToString(part)); err != nil {
			return err
		}
	}
	raw, _ := json.Marshal(index)
	if err = save("device", "current", indexPrefix+string(raw)); err == nil {
		b.bank = index.Bank
	}
	return err
}

func (b *bridge) DeleteDevice(ctx context.Context, d *store.Device) error {
	if ctx.Err() != nil || b.client == nil || d != b.client.Store || d.GetJID().ToNonAD().String() != b.account {
		return invalid
	}
	return b.status("needs_pairing", "revoked")
}
