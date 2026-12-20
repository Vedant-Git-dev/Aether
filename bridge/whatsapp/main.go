// The bridge restores an existing linked device offline. Only the parent
// holds database credentials, the encryption key and the ownership lease.
package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"sync/atomic"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

const liveAccess = false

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
	scope         *scope
	stream        *stream
	fresh         atomic.Bool
	early         *stream
	bootstrap     *enrollmentKeys
	session       *pendingStore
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
	msg := map[string]any{"kind": "status", "capabilities": []string{"restore", "scope"}, "state": state}
	if liveAccess {
		msg["capabilities"] = []string{"restore", "scope", "chat"}
	}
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
		var tag struct{ Kind string }
		if json.Unmarshal(f.Payload, &tag) != nil {
			return invalid
		}
		if liveAccess && tag.Kind == "begin" && b.current.ID == 0 {
			watchdog.Stop()
			return b.pair(f)
		}
		if liveAccess && externalSends && (tag.Kind == "typing" || tag.Kind == "reconcile") {
			watchdog.Reset(90 * time.Second)
			if err = b.delivery(f, b.client); err != nil {
				return err
			}
			continue
		}
		if liveAccess && externalSends && (tag.Kind == "send" || tag.Kind == "send_file" || tag.Kind == "discard_file") {
			watchdog.Reset(90 * time.Second)
			if err = b.external(f, b.client); err != nil {
				return err
			}
			continue
		}
		if liveAccess && (tag.Kind == "owner_reply" || tag.Kind == "owner_file") {
			watchdog.Reset(90 * time.Second)
			if err = b.ownerReply(f); err != nil {
				return err
			}
			continue
		}
		if tag.Kind == "poll" || tag.Kind == "fetch" || tag.Kind == "older" {
			watchdog.Reset(90 * time.Second)
			if err = b.readChat(f); err != nil {
				return err
			}
			continue
		}
		if tag.Kind == "scope" || tag.Kind == "lookup" {
			watchdog.Reset(90 * time.Second)
			if tag.Kind == "scope" {
				err = b.apply(f)
			} else {
				if b.current.ID == 0 || f.ID <= b.current.ID || !b.matches(f.header) {
					return invalid
				}
				b.current = f.header
				err = b.lookup(f.Payload)
			}
			if err != nil {
				return err
			}
			continue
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
			if liveAccess && b.bootstrap != nil {
				b.client.AddEventHandler(func(evt any) {
					switch evt.(type) {
					case *events.OfflineSyncCompleted:
						b.fresh.Store(true)
					case *events.Disconnected:
						b.fresh.Store(false)
					}
				})
				b.holdHistory()
				if err = b.connect(); err != nil {
					return b.status("reconnecting", "temporary")
				}
				defer b.client.Disconnect()
				defer b.closeStream()
			}
			err = b.status("disconnected", "")
		case "pause":
			if b.client == nil {
				return invalid
			}
			b.closeStream()
			b.scope = nil
			err = b.status("disconnected", "")
		case "ping":
			if b.client == nil {
				return invalid
			}
			if err = b.flush(); err != nil {
				return err
			}
			if b.session != nil && !b.client.IsLoggedIn() {
				return b.status("reconnecting", "temporary")
			}
			err = b.status("disconnected", "")
		case "stop":
			if b.session != nil {
				b.client.Disconnect()
			}
			if err = b.flush(); err != nil {
				return err
			}
			return b.status("disconnected", "")
		case "unlink":
			if b.session != nil && b.client.IsLoggedIn() {
				ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
				defer cancel()
				if b.client.Logout(ctx) == nil {
					return b.status("disconnected", "")
				}
			}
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
