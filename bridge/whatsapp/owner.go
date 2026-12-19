package main

import (
	"context"
	"regexp"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
)

var ownerID = regexp.MustCompile("^3EB0[A-F0-9]{18}$")

type ownerUpload struct {
	operation string
	size      int
	file      sink
}

type ownerRequest struct {
	Kind, Operation, Text, Filename string
	ReplyID                         string `json:"reply_id"`
	MediaType                       string `json:"media_type"`
	Chunk                           []byte
	Offset, Size                    int
}

func (s *stream) stage(q ownerRequest) error {
	if q.Size <= 0 || q.Size > maxMedia || len(q.Chunk) == 0 || len(q.Chunk) > 256<<10 || s.file != nil {
		return invalid
	}
	if q.Offset == 0 {
		s.upload = &ownerUpload{q.Operation, q.Size, sink{data: make([]byte, 0, q.Size+26), limit: int64(q.Size + 26)}}
	}
	u := s.upload
	if u == nil || u.size != q.Size || u.operation != q.Operation || len(u.file.data) != q.Offset || q.Offset+len(q.Chunk) > q.Size {
		return invalid
	}
	u.file.data = append(u.file.data, q.Chunk...)
	return nil
}

func (b *bridge) ownerReply(f frame) error {
	var q ownerRequest
	if b.stream == nil || b.scope == nil || !b.matches(f.header) || f.ID <= b.current.ID || decode(f.Payload, &q) != nil || !ownerID.MatchString(q.Operation) {
		return invalid
	}
	b.current = f.header
	receipt := func(outcome string, id any) error {
		return b.write(map[string]any{"kind": "receipt", "operation": q.Operation, "message_id": id, "outcome": outcome})
	}
	if q.Kind == "owner_file" {
		if b.stream.stage(q) != nil {
			return invalid
		}
		return receipt("accepted", nil)
	}
	if q.Kind != "owner_reply" || q.Text == "" || len(q.Text) > 128<<10 || len(q.Chunk) != 0 || len(q.ReplyID) > 512 {
		return invalid
	}
	to, err := types.ParseJID(b.scope.Owner)
	if err != nil || !phoneJID.MatchString(b.scope.Owner) || (b.scope.Owner == b.account) != (b.mode == "personal") {
		return invalid
	}
	ctx, cancel := context.WithTimeout(b.stream.ctx, 7*time.Second)
	defer cancel()
	var quote *waE2E.ContextInfo
	if q.ReplyID != "" {
		quote = &waE2E.ContextInfo{StanzaID: &q.ReplyID, Participant: &b.scope.Owner, QuotedMessage: &waE2E.Message{}}
	}
	msg := &waE2E.Message{}
	if q.Filename != "" {
		u := b.stream.upload
		b.stream.upload = nil
		if u == nil || u.operation != q.Operation || len(u.file.data) != u.size || q.MediaType == "" {
			return invalid
		}
		file, err := b.client.UploadReader(ctx, &u.file, &u.file, whatsmeow.MediaDocument)
		if err != nil || file.FileLength != uint64(u.size) {
			return receipt("refused", nil)
		}
		msg.DocumentMessage = &waE2E.DocumentMessage{
			URL: &file.URL, DirectPath: &file.DirectPath, MediaKey: file.MediaKey,
			FileEncSHA256: file.FileEncSHA256, FileSHA256: file.FileSHA256, FileLength: &file.FileLength,
			FileName: &q.Filename, Mimetype: &q.MediaType, Caption: &q.Text, ContextInfo: quote,
		}
	} else {
		if b.stream.upload != nil && b.stream.upload.operation == q.Operation {
			return invalid
		}
		msg.ExtendedTextMessage = &waE2E.ExtendedTextMessage{Text: &q.Text, ContextInfo: quote}
	}
	result, err := b.client.SendMessage(ctx, to, msg, whatsmeow.SendRequestExtra{ID: q.Operation})
	if err != nil || result.ID != q.Operation {
		return receipt("ambiguous", nil)
	}
	return receipt("accepted", result.ID)
}
