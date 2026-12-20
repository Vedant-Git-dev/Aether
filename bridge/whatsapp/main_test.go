package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"testing"

	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/util/keys"
)

func synthetic() deviceRecord {
	identity := keys.NewKeyPair()
	pre := identity.CreateSignedPreKey(1)
	return deviceRecord{
		ID:    "123:2@s.whatsapp.net",
		LID:   "321:2@lid",
		Noise: keys.NewKeyPair().Priv[:], Identity: identity.Priv[:],
		PreKey: pre.Priv[:], Signature: pre.Signature[:],
		Secret: make([]byte, 32), Registration: 15, KeyID: 1,
		Account: &waAdv.ADVSignedDeviceIdentity{Details: []byte{1}, AccountSignatureKey: make([]byte, 32), AccountSignature: make([]byte, 64), DeviceSignature: make([]byte, 64)},
	}
}

func harness() (*bridge, *bridge, *bytes.Buffer) {
	input, output := new(bytes.Buffer), new(bytes.Buffer)
	b := &bridge{in: input, out: output, current: header{1, 1, 2, new(int64)}, account: "123@s.whatsapp.net"}
	return b, &bridge{out: input, current: b.current}, output
}

func TestRestoreAndSave(t *testing.T) {
	r := synthetic()
	data, _ := json.Marshal(r)
	b, parent, out := harness()
	parent.write(map[string]any{"kind": "records", "revision": 0, "value": string(data)})
	if b.restore() != nil || b.client.IsConnected() || b.client.EnableAutoReconnect || b.client.AutoTrustIdentity || !b.client.ManualHistorySyncDownload {
		t.Fatal("unsafe restore")
	}
	if _, err := readFrame(out); err != nil {
		t.Fatal("missing lookup")
	}
	parent.write(map[string]any{"kind": "records", "revision": 1})
	if b.client.Store.Save(context.Background()) != nil || b.revision != 1 {
		t.Fatal("save failed")
	}
	f, err := readFrame(out)
	var req struct{ Changes []struct{ Value string } }
	if err != nil || json.Unmarshal(f.Payload, &req) != nil || len(req.Changes) != 1 || req.Changes[0].Value != string(data) {
		t.Fatal("device did not round trip")
	}
	parent.write(map[string]any{"kind": "records", "revision": 1})
	if b.client.Store.Save(context.Background()) == nil {
		t.Fatal("accepted stale acknowledgment")
	}
}

func TestInvalidSession(t *testing.T) {
	for _, alter := range []func(*deviceRecord){
		func(r *deviceRecord) { r.ID = "124:1@s.whatsapp.net" },
		func(r *deviceRecord) { r.Noise = nil },
		func(r *deviceRecord) { r.Signature[0] ^= 1 },
		func(r *deviceRecord) { r.Account = nil },
	} {
		r := synthetic()
		alter(&r)
		data, _ := json.Marshal(r)
		b, parent, _ := harness()
		parent.write(map[string]any{"kind": "records", "revision": 0, "value": string(data)})
		if b.restore() == nil || b.client != nil {
			t.Fatal("accepted invalid credentials")
		}
	}
}

func TestFraming(t *testing.T) {
	for _, n := range []uint32{0, 1, maxFrame + 1} {
		var input bytes.Buffer
		binary.Write(&input, binary.BigEndian, n)
		if _, err := readFrame(&input); err == nil {
			t.Fatal("accepted bad length")
		}
	}
	for _, change := range []string{"version", "generation", "permission", "duplicate", "command"} {
		b, parent, _ := harness()
		b.current = header{}
		cmd := command{"start", "personal", "example", new(int64)}
		parent.write(cmd)
		cmd.Kind = "stop"
		parent.current.ID++
		switch change {
		case "version":
			parent.current.Version++
		case "generation":
			parent.current.Generation++
		case "permission":
			*parent.current.Permission = 1
		case "duplicate":
			parent.current.ID--
		case "command":
			cmd.Kind = "send"
		}
		parent.write(cmd)
		if b.run() == nil {
			t.Fatal("accepted invalid command")
		}
	}
}

func TestLifecycle(t *testing.T) {
	b, parent, out := harness()
	b.current = header{}
	cmd := command{"start", "personal", b.account, new(int64)}
	parent.write(cmd)
	cmd.Kind = "restore"
	parent.current.ID++
	parent.write(cmd)
	data, _ := json.Marshal(synthetic())
	parent.write(map[string]any{"kind": "records", "revision": 0, "value": string(data)})
	for _, kind := range []string{"ping", "stop"} {
		cmd.Kind = kind
		parent.current.ID++
		parent.write(cmd)
	}
	if err := b.run(); err != nil {
		t.Fatal("failed to restore")
	}
	for i, id := range []int64{1, 2, 2, 3, 4} {
		f, err := readFrame(out)
		if err != nil || f.ID != id {
			t.Fatal("missing response")
		}
		var payload struct{ Kind, State, Account string }
		if json.Unmarshal(f.Payload, &payload) != nil {
			t.Fatal("invalid payload")
		}
		if i == 1 && payload.Kind != "load" || i != 1 && (payload.Kind != "status" || payload.State != "disconnected") || i >= 2 && payload.Account != b.account {
			t.Fatal("wrong response")
		}
	}
	if out.Len() != 0 || b.client.IsConnected() {
		t.Fatal("unexpected traffic")
	}
}

func TestLargeDeviceSnapshot(t *testing.T) {
	b, parent, out := harness()
	record := synthetic()
	record.PushName = string(bytes.Repeat([]byte("界"), 110000))
	for i := 1; i <= 3; i++ {
		parent.write(map[string]any{"kind": "records", "revision": i})
	}
	if b.saveDevice(record) != nil || b.bank != 1 {
		t.Fatal("save snapshot")
	}
	var values []string
	for range 3 {
		f, err := readFrame(out)
		var msg struct {
			Changes []struct{ Namespace, Ref, Value string }
		}
		if err != nil || json.Unmarshal(f.Payload, &msg) != nil || len(msg.Changes) != 1 {
			t.Fatal("save frame")
		}
		values = append(values, msg.Changes[0].Value)
	}
	parent.write(map[string]any{"kind": "records", "revision": 4})
	if b.saveDevice(record) == nil || b.bank != 1 {
		t.Fatal("published incomplete snapshot")
	}
	for _, i := range []int{2, 0, 1} {
		parent.write(map[string]any{"kind": "records", "revision": 4, "value": values[i]})
	}
	if b.restore() != nil || b.client.Store.PushName != record.PushName {
		t.Fatal("restore snapshot")
	}
}
