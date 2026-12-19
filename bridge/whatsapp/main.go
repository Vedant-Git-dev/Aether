// The bridge restores an existing linked device offline. Only the parent
// holds database credentials, the encryption key and the ownership lease.
package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"time"

	"go.mau.fi/whatsmeow"
)

const maxFrame = 512 << 10

var invalid = errors.New("invalid bridge frame")

type header struct {
	Version    int    `json:"version"`
	ID         int64  `json:"id"`
	Generation int64  `json:"generation"`
	Permission *int64 `json:"permission"`
}

type frame struct {
	header
	Payload json.RawMessage `json:"payload"`
}

type command struct {
	Kind     string `json:"kind"`
	Mode     string `json:"mode"`
	Account  string `json:"account"`
	Revision *int64 `json:"revision"`
}

type bridge struct {
	in            io.Reader
	out           io.Writer
	current       header
	mode, account string
	revision      int64
	client        *whatsmeow.Client
}

func decode(data []byte, v any) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if decoder.Decode(v) != nil || decoder.Decode(new(any)) != io.EOF {
		return invalid
	}
	return nil
}

func readFrame(r io.Reader) (frame, error) {
	var f frame
	var size uint32
	if err := binary.Read(r, binary.BigEndian, &size); err != nil {
		return f, err
	}
	if size == 0 || size > maxFrame {
		return f, invalid
	}
	body := make([]byte, size)
	if _, err := io.ReadFull(r, body); err != nil {
		return f, invalid
	}
	if decode(body, &f) != nil || f.Version != 1 || f.ID <= 0 || f.Generation <= 0 || f.Permission == nil || *f.Permission < 0 {
		return f, invalid
	}
	return f, nil
}

func (b *bridge) write(payload any) error {
	raw, err := json.Marshal(payload)
	if err != nil {
		return invalid
	}
	data, err := json.Marshal(frame{b.current, raw})
	if err != nil || len(data) > maxFrame {
		return invalid
	}
	if err = binary.Write(b.out, binary.BigEndian, uint32(len(data))); err != nil {
		return err
	}
	_, err = b.out.Write(data)
	return err
}

func (b *bridge) status(state, category string) error {
	msg := map[string]any{"kind": "status", "capabilities": []string{"restore"}, "state": state}
	if b.client != nil {
		msg["account"] = b.account
	}
	if category != "" {
		msg["error"] = category
	}
	return b.write(msg)
}

func (b *bridge) matches(h header) bool {
	return h.Generation == b.current.Generation && *h.Permission == *b.current.Permission
}

func (b *bridge) run() error {
	watchdog := time.AfterFunc(90*time.Second, func() { os.Exit(1) })
	defer watchdog.Stop()
	for {
		f, err := readFrame(b.in)
		if err != nil {
			return err
		}
		var cmd command
		if decode(f.Payload, &cmd) != nil || cmd.Revision == nil || *cmd.Revision < 0 {
			return invalid
		}
		if b.current.ID == 0 {
			if cmd.Kind != "start" || (cmd.Mode != "dedicated" && cmd.Mode != "personal") || cmd.Account == "" {
				return invalid
			}
			b.mode, b.account, b.revision = cmd.Mode, cmd.Account, *cmd.Revision
		} else if f.ID <= b.current.ID || !b.matches(f.header) ||
			cmd.Mode != b.mode || cmd.Account != b.account || *cmd.Revision != b.revision || cmd.Kind == "start" {
			return invalid
		}
		b.current = f.header
		watchdog.Reset(90 * time.Second)
		switch cmd.Kind {
		case "start":
			err = b.status("disconnected", "")
		case "restore":
			if b.client != nil {
				return invalid
			}
			if err = b.restore(); err != nil {
				return b.status("needs_pairing", "invalid_session")
			}
			err = b.status("disconnected", "")
		case "ping":
			if b.client == nil {
				return invalid
			}
			err = b.status("disconnected", "")
		case "stop":
			return b.status("disconnected", "")
		case "unlink":
			return b.status("disconnected", "unavailable")
		default:
			return invalid
		}
		if err != nil {
			return err
		}
	}
}

func main() {
	b := bridge{in: os.Stdin, out: os.Stdout}
	if err := b.run(); err != nil && err != io.EOF {
		os.Exit(1)
	}
}
