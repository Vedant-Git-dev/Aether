package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"io"
	"testing"
)

type captureSender struct {
	bytes   int64
	dest    types.JID
	message *waE2E.Message
	fail    bool
}

func (c *captureSender) UploadReader(_ context.Context, r io.Reader, _ io.ReadWriteSeeker, kind whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	if kind != whatsmeow.MediaDocument {
		return whatsmeow.UploadResponse{}, invalid
	}
	h := sha256.New()
	n, err := io.Copy(h, r)
	c.bytes = n
	return whatsmeow.UploadResponse{FileLength: uint64(n), FileSHA256: h.Sum(nil)}, err
}

func (c *captureSender) SendMessage(_ context.Context, to types.JID, msg *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
	c.dest = to
	c.message = msg
	if c.fail {
		return whatsmeow.SendResponse{}, invalid
	}
	return whatsmeow.SendResponse{ID: extra[0].ID}, nil
}

func TestExternalFile(t *testing.T) {
	s := sampleStream()
	b := s.filter
	b.stream = s
	b.scope.Owner = b.account
	c := &captureSender{fail: true}
	q := sendRequest{Account: b.account, Chat: "1@g.us", ChatType: "group"}
	q.Operation = "3EB0012345678901234567"
	run := func() error {
		raw, _ := json.Marshal(q)
		h := b.current
		h.ID++
		return b.external(frame{h, raw}, c)
	}
	q.Kind = "send_file"
	q.Size = maxMedia
	q.Chunk = bytes.Repeat([]byte{7}, 256<<10)
	hash := sha256.New()
	for q.Offset < maxMedia {
		if run() != nil {
			t.Fatal("file refused")
		}
		hash.Write(q.Chunk)
		q.Offset += len(q.Chunk)
	}
	q.Chunk = nil
	q.Size, q.Offset = 0, 0
	q.Kind = "send"
	q.Text = "caption"
	q.Digest = hex.EncodeToString(hash.Sum(nil))
	q.MediaType = "application/octet-stream"
	q.Filename = "report.bin"
	q.Participant = "12025550101@s.whatsapp.net"
	q.ReplyID = "original"
	if run() != nil || c.bytes != maxMedia || c.dest.String() != q.Chat || s.upload != nil {
		t.Fatal("wrong transfer")
	}
	doc := c.message.GetDocumentMessage()
	if doc.GetCaption() != q.Text || doc.GetFileName() != q.Filename || doc.GetContextInfo().GetParticipant() != q.Participant || doc.GetContextInfo().GetStanzaID() != q.ReplyID || !bytes.Contains(b.out.(*bytes.Buffer).Bytes(), []byte("uploaded")) {
		t.Fatal("wrong file or receipt")
	}
	if run() == nil {
		t.Fatal("file silently dropped")
	}
}

func TestExternalScope(t *testing.T) {
	s := sampleStream()
	b := s.filter
	b.stream = s
	b.scope.Owner = b.account
	c := &captureSender{}
	q := sendRequest{Account: b.account, ChatType: "direct"}
	q.Operation = "3EB0012345678901234567"
	q.Text = "message"
	q.Kind = "send"
	for _, chat := range []string{b.account, "12025550102@s.whatsapp.net", "1@g.us", s.filter.scope.Direct[0]} {
		q.Chat = chat
		raw, _ := json.Marshal(q)
		h := b.current
		h.ID++
		h.Generation++
		if b.external(frame{h, raw}, c) == nil {
			t.Fatal("stale link")
		}
		h.Generation--
		err := b.external(frame{h, raw}, c)
		if (err == nil) != (chat == b.scope.Direct[0]) {
			t.Fatal("scope mismatch")
		}
	}
	if c.message.GetExtendedTextMessage().GetText() != q.Text {
		t.Fatal("text changed")
	}
}
